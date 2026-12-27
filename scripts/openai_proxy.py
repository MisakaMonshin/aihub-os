#!/usr/bin/env python3
"""Zero-dependency OpenAI-compatible HTTP + SSE proxy server for AIHub-OSS."""

from __future__ import annotations

import argparse
import base64
import contextlib
import hmac
import secrets
import json
import os
from pathlib import Path
import socket
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import uuid

if __package__:
    from . import agent_hub, multimodal, router, upstream_guard
else:
    import agent_hub
    import multimodal
    import router
    import upstream_guard


DEFAULT_HOST = os.environ.get("AIHUB_PROXY_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("AIHUB_PROXY_PORT", "8787"))
MAX_BODY_BYTES = 25 * 1024 * 1024

EXPOSED_MODELS: List[Dict[str, str]] = [
    {"id": "tier/free", "owned_by": "aihub-router"},
    {"id": "tier/flash", "owned_by": "aihub-router"},
    {"id": "tier/pro", "owned_by": "aihub-router"},
    {"id": "tier/flagship", "owned_by": "aihub-router"},
    {"id": "xai/grok-3-mini", "owned_by": "xai"},
    {"id": "xai/grok-3", "owned_by": "xai"},
    {"id": "openai/gpt-4.1-mini", "owned_by": "openai"},
    {"id": "openai/gpt-4.1", "owned_by": "openai"},
    {"id": "deepseek/deepseek-chat", "owned_by": "deepseek"},
    {"id": "opencode/deepseek-v4.1-flash-free", "owned_by": "opencode"},
    {"id": "opencode/hy4-flash-free", "owned_by": "opencode"},
    {"id": "ollama/llama3.2", "owned_by": "ollama"},
    {"id": "stepfun/step-5", "owned_by": "stepfun"},
]


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(str(val).strip().replace(",", ""))
    except (TypeError, ValueError):
        return default


def _parse_stream_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val)


def _is_loopback_host_header(host_header: Optional[str]) -> bool:
    if not host_header:
        return True
    h = host_header.strip().lower()
    if h.startswith("["):
        return h.startswith("[::1]")
    return h.split(":", 1)[0] in ("127.0.0.1", "localhost")


def _extract_message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for blk in content:
            if isinstance(blk, str):
                parts.append(blk)
            elif isinstance(blk, dict) and blk.get("type") in (None, "text", "input_text"):
                txt = blk.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
        return "\n".join(p for p in parts if p)
    return "" if content is None else str(content)


def flatten_openai_messages(messages: Any) -> str:
    if not isinstance(messages, list) or not messages:
        raise ValueError("'messages' must be a non-empty list.")
    cleaned: List[Tuple[str, str]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            raise ValueError("Each item in 'messages' must be an object.")
        role = str(msg.get("role") or "user").strip().lower()
        text = _extract_message_text(msg.get("content")).strip()
        if text:
            cleaned.append((role, text))
    if not cleaned:
        raise ValueError("'messages' contains no non-empty text content.")
    if len(cleaned) == 1 and cleaned[0][0] == "user":
        return cleaned[0][1]
    return "\n\n".join(f"[{r}]\n{t}" for r, t in cleaned)


_PROXY_MESSAGE_ROLES = ("system", "developer", "user", "assistant")


def normalize_openai_messages(messages: Any) -> List[Dict[str, str]]:
    """Keep the caller's multi-turn role structure as separate {role, content} messages.

    Only role and plain text are kept. tools / tool_calls / function calls are not
    forwarded: this gateway is a plain-text routing proxy. A role outside
    system / developer / user / assistant is rejected with ValueError (HTTP 400).
    """
    if not isinstance(messages, list) or not messages:
        raise ValueError("'messages' must be a non-empty list.")
    kept: List[Dict[str, str]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            raise ValueError("Each item in 'messages' must be an object.")
        role = str(msg.get("role") or "user").strip().lower() or "user"
        if role not in _PROXY_MESSAGE_ROLES:
            # Never silently rewrite an unknown role (e.g. tool / function) into user.
            raise ValueError(
                f"Unsupported message role {role!r}. Supported roles: "
                + ", ".join(_PROXY_MESSAGE_ROLES)
                + ". This plain-text routing proxy does not accept tool or function messages."
            )
        text = _extract_message_text(msg.get("content")).strip()
        if text:
            kept.append({"role": role, "content": text})
    if not kept:
        raise ValueError("'messages' contains no non-empty text content.")
    return kept


def role_labeled_transcript(messages: List[Dict[str, str]]) -> str:
    """Render normalized messages as a plain-text transcript with [role] labels."""
    return "\n\n".join(f"[{m['role']}]\n{m['content']}" for m in messages)


def extract_openai_images(messages: Any) -> List[str]:
    if not isinstance(messages, list):
        return []
    images: List[str] = []
    for msg in messages:
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
            continue
        for blk in msg["content"]:
            if not isinstance(blk, dict) or blk.get("type") != "image_url":
                continue
            iu = blk.get("image_url")
            if isinstance(iu, dict) and isinstance(iu.get("url"), str) and iu["url"].strip():
                images.append(iu["url"].strip())
            elif isinstance(iu, str) and iu.strip():
                images.append(iu.strip())
            else:
                raise ValueError("Invalid 'image_url' block in messages.")
    return images


def resolve_proxy_model(model_name: Optional[str]) -> Tuple[str, str, Optional[str]]:
    raw = str(model_name or "tier/free").strip() or "tier/free"
    lower = raw.lower()
    if lower.startswith("tier/"):
        return "tier", router.normalize_tier(lower.split("/", 1)[1]), None
    if lower in router.TIER_CHAINS or lower in router.TIER_ALIASES:
        return "tier", router.normalize_tier(lower), None

    hub = agent_hub.AgentHub()
    known = set(hub.available_platforms.keys())
    sep = ":" if ":" in raw else ("/" if "/" in raw else "")
    if sep:
        plat_raw, mod_raw = raw.split(sep, 1)
        norm_plat = hub._normalize_platform(plat_raw)
        if norm_plat not in known:
            raise ValueError(f"Unknown platform '{plat_raw}' in model '{raw}'.")
        target_model = raw if (norm_plat == "opencode" and sep == "/") else (mod_raw.strip() or None)
        if router.is_promo_expired(norm_plat, target_model or hub._recommended_model(norm_plat) or ""):
            raise ValueError(f"Model '{raw}' is an expired promo route.")
        return "direct", norm_plat, target_model
    raise ValueError(f"Unrecognized model '{raw}'. Use 'tier/free|flash|pro|flagship' or 'platform/model'.")


class AIHubHTTPServer(ThreadingHTTPServer):
    allow_unauthenticated = False
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        RequestHandlerClass: Any,
        *,
        route_fn: Callable[..., Dict[str, Any]] = router.route_query,
        direct_fn: Callable[..., Dict[str, Any]] = router.direct_query,
        vision_fn: Callable[..., Dict[str, Any]] = multimodal.vision_query,
        image_fn: Callable[..., Dict[str, Any]] = multimodal.generate_image,
        state_dir: Optional[Path] = None,
    ) -> None:
        self.route_fn = route_fn
        self.direct_fn = direct_fn
        self.vision_fn = vision_fn
        self.image_fn = image_fn
        self.state_dir = state_dir
        super().__init__(server_address, RequestHandlerClass)


class AIHubHTTPServerV6(AIHubHTTPServer):
    address_family = socket.AF_INET6


class OpenAIProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    sse_ping_interval = 5.0
    sse_timeout = 300.0

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_cors_headers(self) -> None:
        origin = self.headers.get("Origin")
        if origin and origin in self._allowed_origins():
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-AIHub-Tag")

    def _send_json(self, status: int, payload: Dict[str, Any], *, close_conn: bool = False) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        if close_conn:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(encoded)

    def _send_error_json(self, status: int, message: str, err_type: str = "invalid_request_error", *, close_conn: bool = False) -> None:
        self._send_json(status, {"error": {"message": upstream_guard.redact_sensitive(message), "type": err_type, "code": status}}, close_conn=close_conn)

    def _allowed_origins(self):
        return {v.strip() for v in os.environ.get("AIHUB_PROXY_ALLOWED_ORIGINS", "").split(",") if v.strip() and v.strip() != "*"}

    def _reject_bad_origin_or_host(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is not None and origin not in self._allowed_origins():
            self._send_error_json(HTTPStatus.FORBIDDEN, "Origin rejected", "forbidden_origin", close_conn=True)
            return True
        if not _is_loopback_host_header(self.headers.get("Host")):
            self._send_error_json(HTTPStatus.FORBIDDEN, "Rejected non-loopback Host header.", "forbidden", close_conn=True)
            return True
        return False

    def _reject_if_untrusted(self) -> bool:
        if self._reject_bad_origin_or_host():
            return True
        if getattr(self.server, "allow_unauthenticated", False):
            return False
        expected_key = os.environ.get("AIHUB_PROXY_API_KEY", "").strip()
        if not expected_key:
            self._send_error_json(HTTPStatus.UNAUTHORIZED, "Configure AIHUB_PROXY_API_KEY before use", "unauthorized", close_conn=True)
            return True
        auth = str(self.headers.get("Authorization") or "").strip()
        got = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not hmac.compare_digest(got.encode("utf-8"), expected_key.encode("utf-8")):
            self._send_error_json(HTTPStatus.UNAUTHORIZED, "Invalid or missing Bearer token.", "unauthorized", close_conn=True)
            return True
        return False

    def _read_json_body(self) -> Dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            raise ValueError("Missing Content-Length header.")
        length = int(raw_len)
        if length <= 0 or length > MAX_BODY_BYTES:
            raise ValueError(f"Invalid Content-Length: {length}")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8", errors="replace"))
        if not isinstance(data, dict):
            raise ValueError("Request body must be a JSON object.")
        return data

    def do_OPTIONS(self) -> None:
        if self._reject_bad_origin_or_host():
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        if self._reject_if_untrusted():
            return
        path = urlparse(self.path).path.rstrip("/")
        if path in ("", "/", "/health"):
            self._send_json(HTTPStatus.OK, {"ok": True, "service": "aihub-oss-proxy"})
            return
        if path == "/v1/models":
            created = int(time.time())
            rows = [{"id": m["id"], "object": "model", "created": created, "owned_by": m["owned_by"]} for m in EXPOSED_MODELS]
            self._send_json(HTTPStatus.OK, {"object": "list", "data": rows})
            return
        self._send_error_json(HTTPStatus.NOT_FOUND, f"Unknown endpoint: {path}", "not_found")

    def _run_completion(self, kind: str, target: str, model_arg: Optional[str], prompt: str, *, images: Optional[List[str]], tag: Optional[str], messages: Optional[List[Dict[str, str]]] = None) -> Dict[str, Any]:
        srv: AIHubHTTPServer = self.server  # type: ignore[assignment]
        if images:
            return srv.vision_fn(prompt=prompt, images=images, tier=(target if kind == "tier" else "pro"), platform=(None if kind == "tier" else target), model=model_arg, caller="proxy", tag=tag, state_dir=srv.state_dir)
        # Plain-text routing proxy: do not force the INLINE_ONLY_RULE worker preamble,
        # and hand the caller's role-structured messages to the router unchanged.
        extra: Dict[str, Any] = {"inline_only": False}
        if messages:
            extra["messages"] = [dict(m) for m in messages]
        if kind == "tier":
            return srv.route_fn(prompt=prompt, tier=target, caller="proxy", tag=tag, state_dir=srv.state_dir, **extra)
        return srv.direct_fn(platform=target, model=model_arg, prompt=prompt, caller="proxy", tag=tag, state_dir=srv.state_dir, **extra)

    def _handle_sse_completion(self, *, kind: str, target: str, model_arg: Optional[str], requested_model: str, prompt: str, images: Optional[List[str]], tag: Optional[str], messages: Optional[List[Dict[str, str]]] = None) -> None:
        req_id = f"chatcmpl-{uuid.uuid4().hex[:20]}"
        created = int(time.time())
        try:
            self.connection.settimeout(max(float(self.sse_timeout), float(self.sse_ping_interval) + 5.0))
            self.send_response(HTTPStatus.OK)
            self._send_cors_headers()
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return

        result_box: Dict[str, Any] = {}
        done_ev = threading.Event()

        def _worker() -> None:
            try:
                result_box["res"] = self._run_completion(kind, target, model_arg, prompt, images=images, tag=tag, messages=messages)
            except Exception as exc:
                result_box["err"] = upstream_guard.redact_sensitive(str(exc))
            finally:
                done_ev.set()

        threading.Thread(target=_worker, daemon=True).start()
        try:
            deadline = time.monotonic() + float(self.sse_timeout)
            while not done_ev.wait(timeout=float(self.sse_ping_interval)):
                if time.monotonic() >= deadline:
                    result_box.setdefault("err", f"Upstream completion timed out after {self.sse_timeout}s")
                    break
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()

            if "err" in result_box:
                err_chunk = {
                    "id": req_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": requested_model,
                    "choices": [{"index": 0, "delta": {"role": "assistant", "content": f"[AIHub Error] {result_box['err']}"}, "finish_reason": "stop"}],
                    "x_aihub": {"error": True, "message": str(result_box["err"])},
                }
                self.wfile.write(f"data: {json.dumps(err_chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return

            res = result_box["res"]
            text = str(res.get("response") or "")
            for idx in range(0, len(text), 64):
                chunk = {
                    "id": req_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": requested_model,
                    "choices": [{"index": 0, "delta": {"content": text[idx : idx + 64]}, "finish_reason": None}],
                }
                self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.flush()
            stop_chunk = {
                "id": req_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": requested_model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "x_aihub": {"platform": res.get("platform"), "model": res.get("model"), "latency_s": res.get("latency_s"), "ttft_ms": res.get("ttft_ms"), "tok_s": res.get("tok_s")},
            }
            self.wfile.write(f"data: {json.dumps(stop_chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return

    def do_POST(self) -> None:
        if self._reject_if_untrusted():
            return
        path = urlparse(self.path).path.rstrip("/")
        tag = self.headers.get("X-AIHub-Tag")
        srv: AIHubHTTPServer = self.server  # type: ignore[assignment]

        if path == "/v1/images/generations":
            try:
                body = self._read_json_body()
                prompt = str(body.get("prompt") or "").strip()
                if not prompt:
                    raise ValueError("'prompt' must be a non-empty string.")
                upstream_guard.assert_privacy_clean(prompt)
                res = srv.image_fn(prompt=prompt, size=str(body.get("size") or "1024x1024"), n=int(body.get("n") or 1), caller="proxy", tag=tag, state_dir=srv.state_dir)
                items = [{"local_path": p, "b64_json": base64.b64encode(Path(p).read_bytes()).decode("ascii")} for p in (res.get("files") or []) if Path(p).is_file()]
                self._send_json(HTTPStatus.OK, {"created": int(time.time()), "data": items})
            except upstream_guard.PrivacyPreflightError:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "Privacy preflight blocked request.")
                return
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            except Exception as exc:
                self._send_error_json(HTTPStatus.BAD_GATEWAY, str(exc), "upstream_error")
            return

        if path != "/v1/chat/completions":
            self._send_error_json(HTTPStatus.NOT_FOUND, f"Unknown endpoint: {path}", "not_found")
            return

        try:
            body = self._read_json_body()
            messages = body.get("messages")
            chat_messages = normalize_openai_messages(messages)
            # Plain-text fallback for backends without a messages channel; roles stay
            # structured in chat_messages for OpenAI-compatible upstreams.
            prompt = "\n\n".join(m["content"] for m in chat_messages)
            upstream_guard.assert_privacy_clean(prompt)
            for m in chat_messages:
                upstream_guard.assert_privacy_clean(m["content"])
            images = extract_openai_images(messages)
            if images:
                multimodal.validate_image_inputs(images)
                # The vision backend takes one prompt string and has no messages
                # channel, so send a role-labeled plain-text transcript instead of
                # dropping the multi-turn roles.
                prompt = role_labeled_transcript(chat_messages)
            requested_model = str(body.get("model") or "tier/free")
            kind, target, model_arg = resolve_proxy_model(requested_model)
        except upstream_guard.PrivacyPreflightError:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "Privacy preflight blocked request.")
            return
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        if _parse_stream_flag(body.get("stream", False)):
            self._handle_sse_completion(kind=kind, target=target, model_arg=model_arg, requested_model=requested_model, prompt=prompt, images=images, tag=tag, messages=chat_messages)
            return

        try:
            res = self._run_completion(kind, target, model_arg, prompt, images=images, tag=tag, messages=chat_messages)
            usage = res.get("usage") if isinstance(res.get("usage"), dict) else {}
            in_tok = _safe_int(usage.get("prompt_tokens") or usage.get("input_tokens"), 0)
            out_tok = _safe_int(usage.get("completion_tokens") or usage.get("output_tokens"), 0)
            payload = {
                "id": f"chatcmpl-{uuid.uuid4().hex[:20]}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": requested_model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": str(res.get("response") or "")}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": in_tok, "completion_tokens": out_tok, "total_tokens": in_tok + out_tok},
                "x_aihub": {"platform": res.get("platform"), "model": res.get("model"), "latency_s": res.get("latency_s"), "ttft_ms": res.get("ttft_ms"), "tok_s": res.get("tok_s")},
            }
            self._send_json(HTTPStatus.OK, payload)
        except Exception as exc:
            self._send_error_json(HTTPStatus.BAD_GATEWAY, str(exc), "upstream_error")


def create_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, **kwargs: Any) -> AIHubHTTPServer:
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(f"Refusing non-loopback host '{host}' for local AIHub proxy.")
    cls = AIHubHTTPServerV6 if host == "::1" else AIHubHTTPServer
    return cls((host, port), OpenAIProxyHandler, **kwargs)


def main() -> int:
    if __package__:
        from .env_loader import load_env
    else:
        from env_loader import load_env
    load_env()
    parser = argparse.ArgumentParser(description="Zero-dependency OpenAI-compatible HTTP + SSE proxy for AIHub-OSS")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument(
        "--allow-unauthenticated",
        action="store_true",
        help="DANGEROUS: allow local requests without Bearer token. Prefer AIHUB_PROXY_API_KEY.",
    )
    args = parser.parse_args()
    if not os.environ.get("AIHUB_PROXY_API_KEY", "").strip():
        if args.allow_unauthenticated:
            print("[AIHub-OSS Proxy] WARNING: --allow-unauthenticated enabled; Bearer auth disabled. Loopback only.", flush=True)
        else:
            token = secrets.token_urlsafe(32)
            os.environ["AIHUB_PROXY_API_KEY"] = token
            print("[AIHub-OSS Proxy] Generated ephemeral local Bearer token (override with AIHUB_PROXY_API_KEY).", flush=True)
            print(f"[AIHub-OSS Proxy] Authorization: Bearer {token}", flush=True)
    srv = create_server(host=args.host, port=args.port)
    srv.allow_unauthenticated = bool(args.allow_unauthenticated)
    print(f"[AIHub-OSS Proxy] Listening on http://{srv.server_address[0]}:{srv.server_address[1]}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
