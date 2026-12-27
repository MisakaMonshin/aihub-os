#!/usr/bin/env python3
"""
OpenAI-Compatible & xAI Grok REST/SSE Provider Bridge (Zero Third-Party Deps)
=============================================================================
Supports xAI (`XAI_API_KEY`), OpenAI (`OPENAI_API_KEY`), DeepSeek (`DEEPSEEK_API_KEY`),
OpenRouter (`OPENROUTER_API_KEY`), local Ollama (`OLLAMA_BASE_URL`), and custom endpoints.
"""

from __future__ import annotations

import argparse
import codecs
from concurrent.futures import ThreadPoolExecutor, as_completed
import contextlib
import json
import os
import random
import re
import sys
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple, Union
import urllib.error
import urllib.request

if __package__:
    from . import ledger
else:
    import ledger


DEFAULT_CONCURRENCY = 4
MAX_CONCURRENCY = 8

PROVIDERS: Dict[str, Dict[str, Any]] = {
    "xai": {
        "label": "xAI Grok",
        "env_key": "XAI_API_KEY",
        "env_base": "XAI_BASE_URL",
        "default_base_url": "https://api.x.ai/v1",
        "env_model": "XAI_DEFAULT_MODEL",
        "default_model": "grok-3-mini",
        "requires_key": True,
        "models": [
            {"id": "grok-3-mini", "name": "Grok 3 Mini", "tier": "flash", "vision": False},
            {"id": "grok-3", "name": "Grok 3", "tier": "flagship", "vision": False},
            {"id": "grok-2-vision-1212", "name": "Grok 2 Vision", "tier": "pro", "vision": True},
        ],
    },
    "openai": {
        "label": "OpenAI",
        "env_key": "OPENAI_API_KEY",
        "env_base": "OPENAI_BASE_URL",
        "default_base_url": "https://api.openai.com/v1",
        "env_model": "OPENAI_DEFAULT_MODEL",
        "default_model": "gpt-4.1-mini",
        "requires_key": True,
        "models": [
            {"id": "gpt-4.1-nano", "name": "GPT-4.1 Nano", "tier": "flash", "vision": True},
            {"id": "gpt-4.1-mini", "name": "GPT-4.1 Mini", "tier": "pro", "vision": True},
            {"id": "gpt-4.1", "name": "GPT-4.1", "tier": "flagship", "vision": True},
        ],
    },
    "deepseek": {
        "label": "DeepSeek",
        "env_key": "DEEPSEEK_API_KEY",
        "env_base": "DEEPSEEK_BASE_URL",
        "default_base_url": "https://api.deepseek.com/v1",
        "env_model": "DEEPSEEK_DEFAULT_MODEL",
        "default_model": "deepseek-chat",
        "requires_key": True,
        "models": [
            {"id": "deepseek-chat", "name": "DeepSeek Chat", "tier": "pro", "vision": False},
            {"id": "deepseek-reasoner", "name": "DeepSeek Reasoner", "tier": "flagship", "vision": False},
        ],
    },
    "openrouter": {
        "label": "OpenRouter",
        "env_key": "OPENROUTER_API_KEY",
        "env_base": "OPENROUTER_BASE_URL",
        "default_base_url": "https://openrouter.ai/api/v1",
        "env_model": "OPENROUTER_DEFAULT_MODEL",
        "default_model": "openrouter/auto",
        "requires_key": True,
        "models": [
            {"id": "openrouter/auto", "name": "OpenRouter Auto", "tier": "pro", "vision": False},
        ],
    },
    "stepfun": {
        "label": "StepFun",
        "env_key": "STEP_API_KEY",
        "env_base": "STEP_BASE_URL",
        "default_base_url": "https://api.stepfun.com/v1",
        "env_model": "STEP_DEFAULT_MODEL",
        "default_model": "step-5",
        "requires_key": True,
        "models": [
            {"id": "step-3.7-flash", "name": "Step 3.7 Flash", "tier": "flash", "vision": False},
            {"id": "step-5", "name": "Step 5", "tier": "pro", "vision": False},
        ],
    },
    "ollama": {
        "label": "Ollama (Local)",
        "env_key": "OLLAMA_API_KEY",
        "env_base": "OLLAMA_BASE_URL",
        "default_base_url": "http://127.0.0.1:11434/v1",
        "env_model": "OLLAMA_DEFAULT_MODEL",
        "default_model": "llama3.2",
        "requires_key": False,
        "models": [
            {"id": "llama3.2", "name": "Llama 3.2 (Local)", "tier": "free", "vision": False},
        ],
    },
    "custom": {
        "label": "Custom OpenAI-Compatible",
        "env_key": "AIHUB_CUSTOM_API_KEY",
        "env_base": "AIHUB_CUSTOM_BASE_URL",
        "default_base_url": "",
        "env_model": "AIHUB_CUSTOM_MODEL",
        "default_model": "default",
        "requires_key": False,
        "models": [],
    },
}

_AUTH_RE = re.compile(r"(Bearer\s+)[^\s\"']+", re.IGNORECASE)


def _sanitize_error(text: Any, limit: int = 300) -> str:
    cleaned = _AUTH_RE.sub(r"\1[REDACTED]", str(text or ""))
    return cleaned.replace("\r", " ").replace("\n", " ").strip()[:limit]


def normalize_provider(provider: str) -> str:
    key = str(provider or "xai").strip().lower().replace("-", "_")
    aliases = {"grok": "xai", "x.ai": "xai", "local": "ollama"}
    norm = aliases.get(key, key)
    if norm not in PROVIDERS:
        raise ValueError(f"Unknown OpenAI-compatible provider '{provider}'. Choose from {sorted(PROVIDERS)}")
    return norm


def resolve_provider_config(provider: str) -> Dict[str, Any]:
    """Resolve base_url, default model, and API-key presence (never logs raw keys)."""
    norm = normalize_provider(provider)
    spec = PROVIDERS[norm]
    base_url = os.environ.get(spec["env_base"], "").strip() or spec["default_base_url"]
    base_url = base_url.rstrip("/")
    api_key = os.environ.get(spec["env_key"], "").strip()
    default_model = os.environ.get(spec["env_model"], "").strip() or spec["default_model"]

    if norm == "custom":
        ready = bool(base_url)
    elif norm == "ollama":
        ready = bool(base_url)
    else:
        ready = bool(api_key and base_url)

    return {
        "provider": norm,
        "label": spec["label"],
        "base_url": base_url,
        "default_model": default_model,
        "requires_key": bool(spec["requires_key"]),
        "has_api_key": bool(api_key),
        "ready": ready,
        "env_key": spec["env_key"],
        "env_base": spec["env_base"],
        "models": [dict(m) for m in spec["models"]],
    }


def resolve_secret_key(provider: str) -> str:
    norm = normalize_provider(provider)
    return os.environ.get(PROVIDERS[norm]["env_key"], "").strip()


def check_status(provider: str = "xai", *, offline: bool = True, timeout: int = 6) -> Dict[str, Any]:
    cfg = resolve_provider_config(provider)
    out = {
        "platform": cfg["provider"],
        "label": cfg["label"],
        "ready": cfg["ready"],
        "has_api_key": cfg["has_api_key"],
        "base_url": cfg["base_url"],
        "default_model": cfg["default_model"],
        "models_count": len(cfg["models"]),
        "offline": offline,
    }
    if cfg["provider"] == "ollama":
        out["hint"] = "Start ollama serve and pull the configured model; default http://127.0.0.1:11434/v1. Set OLLAMA_BASE_URL to override. Offline readiness is configuration only."
    if not offline and cfg["base_url"] and (cfg["has_api_key"] or not cfg["requires_key"]):
        try:
            models = list_models(provider=cfg["provider"], offline=False, timeout=timeout)
            out["ready"] = True
            out["models_count"] = len(models)
        except Exception as exc:
            out["probe_error"] = _sanitize_error(exc)
            if cfg["provider"] == "ollama":
                out["ready"] = False
    return out


def list_models(provider: str = "xai", *, offline: bool = True, timeout: int = 8) -> List[Dict[str, Any]]:
    cfg = resolve_provider_config(provider)
    builtins = [dict(m) for m in cfg["models"]]
    if offline or not cfg["base_url"]:
        return builtins
    api_key = resolve_secret_key(cfg["provider"])
    if cfg["requires_key"] and not api_key:
        return builtins

    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(f"{cfg['base_url']}/models", headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        return builtins
    out: List[Dict[str, Any]] = []
    known = {m["id"]: m for m in builtins}
    for row in rows:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        mid = str(row["id"])
        item = dict(known.get(mid, {"id": mid, "name": mid}))
        item["live_listed"] = True
        if row.get("owned_by"):
            item["owned_by"] = row["owned_by"]
        out.append(item)
    return out or builtins


_CREDIT_KEYS = ("total_credits", "cost_credits", "cost", "credit")


def _numeric_credit(value: Any) -> Optional[float]:
    """Return a finite reported credit amount, or None when the value is not a cost."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip().replace(",", "")
        if not value:
            return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _reported_credits(*mappings: Any) -> Optional[float]:
    """Return the first credit amount the upstream actually reported."""
    for mapping in mappings:
        if not isinstance(mapping, dict):
            continue
        for key in _CREDIT_KEYS:
            if key not in mapping:
                continue
            number = _numeric_credit(mapping.get(key))
            if number is not None:
                return number
    return None


def _parse_sse_stream(
    lines_iter: Iterable[Union[str, bytes]],
    started_mono: float,
) -> Tuple[str, str, Dict[str, Any], Optional[float], Optional[float], int, Optional[float]]:
    """Parse OpenAI-compatible SSE stream into (content, reasoning, usage, ttft_ms, gen_s, chunks, reported_credits)."""
    content_parts: List[str] = []
    reasoning_parts: List[str] = []
    usage: Dict[str, Any] = {}
    reported_credits: Optional[float] = None
    first_token_mono: Optional[float] = None
    chunk_count = 0
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buf = ""

    def _handle_line(raw_line: str) -> bool:
        nonlocal usage, first_token_mono, chunk_count, reported_credits
        line = raw_line.rstrip("\r\n").strip()
        if not line or line.startswith(":") or not line.startswith("data:"):
            return True
        payload = line[5:].strip()
        if not payload:
            return True
        if payload == "[DONE]":
            return False
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            return True
        if not isinstance(obj, dict):
            return True
        if isinstance(obj.get("usage"), dict) and obj["usage"]:
            usage = obj["usage"]
        found_credits = _reported_credits(obj, obj.get("usage") if isinstance(obj.get("usage"), dict) else None)
        if found_credits is not None:
            reported_credits = found_credits
        if isinstance(obj.get("error"), dict):
            msg = obj["error"].get("message") or obj["error"].get("code") or "Upstream SSE error"
            raise RuntimeError(_sanitize_error(msg))
        for ch in obj.get("choices") or []:
            if not isinstance(ch, dict):
                continue
            delta = ch.get("delta") if isinstance(ch.get("delta"), dict) else {}
            r_piece = delta.get("reasoning_content")
            c_piece = delta.get("content")
            if isinstance(r_piece, str) and r_piece:
                chunk_count += 1
                if first_token_mono is None:
                    first_token_mono = time.monotonic()
                reasoning_parts.append(r_piece)
            if isinstance(c_piece, str) and c_piece:
                chunk_count += 1
                if first_token_mono is None:
                    first_token_mono = time.monotonic()
                content_parts.append(c_piece)
            msg = ch.get("message") if isinstance(ch.get("message"), dict) else {}
            mc = msg.get("content")
            if isinstance(mc, str) and mc and not delta:
                chunk_count += 1
                if first_token_mono is None:
                    first_token_mono = time.monotonic()
                content_parts.append(mc)
        return True

    stopped = False
    for chunk in lines_iter:
        text_chunk = decoder.decode(bytes(chunk), final=False) if isinstance(chunk, (bytes, bytearray)) else str(chunk)
        buf += text_chunk.replace("\r\n", "\n").replace("\r", "\n")
        while "\n" in buf:
            ln, buf = buf.split("\n", 1)
            if not _handle_line(ln):
                stopped = True
                break
        if stopped:
            break
    if not stopped:
        tail = decoder.decode(b"", final=True)
        buf += tail.replace("\r\n", "\n").replace("\r", "\n")
        if buf.strip():
            _handle_line(buf)

    end_mono = time.monotonic()
    ttft_ms = round((first_token_mono - started_mono) * 1000.0, 1) if first_token_mono is not None else None
    gen_s = round(max(0.0, end_mono - first_token_mono), 3) if first_token_mono is not None else None
    return "".join(content_parts).strip(), "".join(reasoning_parts).strip(), usage, ttft_ms, gen_s, chunk_count, reported_credits


def _read_http_error(exc: urllib.error.HTTPError) -> str:
    try:
        raw = exc.read().decode("utf-8", errors="replace").strip()
    except Exception:
        raw = ""
    finally:
        with contextlib.suppress(Exception):
            exc.close()
    if raw:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                err_obj = obj.get("error")
                msg = err_obj.get("message") if isinstance(err_obj, dict) else (obj.get("message") or obj.get("error"))
                if msg:
                    return f"HTTP {exc.code}: {_sanitize_error(msg)}"
        except Exception:
            pass
    return f"HTTP {exc.code}: {_sanitize_error(raw or exc.reason)}"


def _build_headers(provider: str, api_key: str) -> Dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if provider == "openrouter":
        headers.setdefault("X-Title", "AIHub-OSS")
    return headers


def query(
    prompt: str,
    model: Optional[str] = None,
    *,
    provider: str = "xai",
    timeout: int = 120,
    reasoning_effort: Optional[str] = None,
    system_prompt: Optional[str] = None,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    stream: bool = True,
    return_usage: bool = False,
    as_dict: bool = False,
    messages: Optional[Sequence[Dict[str, Any]]] = None,
) -> Any:
    """Send a chat completion request to any OpenAI-compatible provider (xAI, OpenAI, DeepSeek, Ollama, etc.)."""
    if messages is None and (not isinstance(prompt, str) or not prompt.strip()):
        raise ValueError("Prompt must be a non-empty string.")
    cfg = resolve_provider_config(provider)
    norm_prov = cfg["provider"]
    base_url = cfg["base_url"]
    if not base_url:
        raise RuntimeError(f"Provider '{norm_prov}' is missing base URL ({cfg['env_base']}).")
    api_key = resolve_secret_key(norm_prov)
    if cfg["requires_key"] and not api_key:
        raise RuntimeError(f"Provider '{norm_prov}' requires environment variable {cfg['env_key']}.")

    eff_model = str(model or cfg["default_model"]).strip()
    want_dict = bool(return_usage or as_dict)

    chat_messages: List[Dict[str, str]] = []
    if messages is not None:
        # Preserve caller role structure (system/user/assistant turns) instead of
        # collapsing it into one user message. Only role + text content are sent.
        if not isinstance(messages, (list, tuple)) or not messages:
            raise ValueError("'messages' must be a non-empty list.")
        for msg in messages:
            if not isinstance(msg, dict):
                raise ValueError("Each item in 'messages' must be an object.")
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                chat_messages.append({"role": str(msg.get("role") or "user").strip().lower() or "user", "content": content})
        if not chat_messages:
            raise ValueError("'messages' contains no non-empty text content.")
    else:
        if system_prompt and system_prompt.strip():
            chat_messages.append({"role": "system", "content": system_prompt.strip()})
        chat_messages.append({"role": "user", "content": prompt})

    payload: Dict[str, Any] = {
        "model": eff_model,
        "messages": chat_messages,
        "stream": bool(stream),
    }
    if stream:
        payload["stream_options"] = {"include_usage": True}
    if max_tokens is not None and int(max_tokens) > 0:
        payload["max_tokens"] = int(max_tokens)
    if reasoning_effort is not None:
        payload["reasoning_effort"] = reasoning_effort
    if temperature is not None:
        payload["temperature"] = float(temperature)

    headers = _build_headers(norm_prov, api_key)
    if stream:
        headers["Accept"] = "text/event-stream, application/json"

    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    t0 = time.perf_counter()
    deadline = time.monotonic() + max(1.0, float(timeout or 120))
    max_attempts = 3

    text = ""
    reasoning = ""
    usage: Dict[str, Any] = {}
    reported_credits: Optional[float] = None
    ttft_ms: Optional[float] = None
    gen_s: Optional[float] = None
    chunks = 0
    actual_model = eff_model

    for attempt in range(max_attempts):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(f"{norm_prov}:{eff_model} timed out after {timeout}s.")
        attempt_started_mono = time.monotonic()
        req = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=body_bytes,
            headers=headers,
            method="POST",
        )
        try:
            resp = urllib.request.urlopen(req, timeout=max(1.0, remaining))
        except urllib.error.HTTPError as exc:
            detail = _read_http_error(exc)
            if exc.code in (429, 502, 503, 504) and attempt < max_attempts - 1:
                delay = min(4.0, 0.5 * (2 ** attempt) + random.uniform(0.05, 0.25))
                if time.monotonic() + delay < deadline:
                    time.sleep(delay)
                    continue
            raise RuntimeError(f"{norm_prov}:{eff_model} failed ({detail})") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < max_attempts - 1 and (deadline - time.monotonic()) > 1.0:
                time.sleep(min(2.0, 0.4 * (2 ** attempt)))
                continue
            raise RuntimeError(f"{norm_prov}:{eff_model} transport error: {_sanitize_error(exc)}") from exc

        with resp:
            ctype = str(resp.headers.get("Content-Type") or "").lower()
            if stream and "text/event-stream" in ctype:
                text, reasoning, usage, ttft_ms, gen_s, chunks, reported_credits = _parse_sse_stream(resp, attempt_started_mono)
            else:
                raw = resp.read().decode("utf-8", errors="replace")
                obj = json.loads(raw)
                actual_model = str(obj.get("model") or eff_model)
                usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
                reported_credits = _reported_credits(obj, usage)
                choices = obj.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    msg = choices[0].get("message") or {}
                    text = str(msg.get("content") or "").strip()
                    reasoning = str(msg.get("reasoning_content") or "").strip()
        break

    if not text and reasoning:
        text = reasoning
    if not text.strip():
        raise RuntimeError(f"{norm_prov}:{eff_model} returned an empty response.")

    latency_s = round(time.perf_counter() - t0, 3)
    if not want_dict:
        return text

    out_tok = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    spd = ledger.compute_speed_metrics(
        output_tokens=out_tok,
        text=text,
        latency_s=latency_s,
        ttft_ms=ttft_ms,
        gen_s=gen_s,
        stream_chunks=chunks,
    )
    return {
        "ok": True,
        "platform": norm_prov,
        "model": actual_model,
        "result": text,
        "response": text,
        "reasoning": reasoning,
        "usage": usage,
        "latency_s": latency_s,
        "ttft_ms": spd["ttft_ms"],
        "gen_s": spd["gen_s"],
        "tok_s": spd["tok_s"],
        "e2e_tok_s": spd["e2e_tok_s"],
        "output_tokens": spd["output_tokens"],
        "tok_estimated": spd["tok_estimated"],
        "total_credits": reported_credits,
        "credits_source": None if reported_credits is not None else ledger.CREDITS_NOT_REPORTED,
    }


def batch_query(
    prompts: Sequence[str],
    *,
    provider: str = "xai",
    model: Optional[str] = None,
    max_concurrency: int = DEFAULT_CONCURRENCY,
    timeout: int = 120,
    models: Optional[Sequence[Optional[str]]] = None,
    reasoning_effort: Optional[str] = None,
    fail_fast: bool = False,
    on_result: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> List[Dict[str, Any]]:
    """Run multiple prompts in bounded parallel against an OpenAI-compatible provider."""
    prompt_list = list(prompts or [])
    if not prompt_list:
        return []
    workers = max(1, min(MAX_CONCURRENCY, int(max_concurrency or DEFAULT_CONCURRENCY), len(prompt_list)))
    model_seq = list(models) if models and len(models) == len(prompt_list) else [model] * len(prompt_list)
    results: List[Optional[Dict[str, Any]]] = [None] * len(prompt_list)

    def _run_one(idx: int) -> Dict[str, Any]:
        t0 = time.perf_counter()
        eff_model = model_seq[idx]
        try:
            res = query(prompt_list[idx], model=eff_model, provider=provider, timeout=timeout, as_dict=True, reasoning_effort=reasoning_effort)
            res["index"] = idx
            return res
        except Exception as exc:
            return {
                "index": idx,
                "ok": False,
                "platform": provider,
                "model": eff_model or resolve_provider_config(provider)["default_model"],
                "response": "",
                "latency_s": round(time.perf_counter() - t0, 3),
                "error": _sanitize_error(exc),
            }

    executor = ThreadPoolExecutor(max_workers=workers)
    futs = {executor.submit(_run_one, idx): idx for idx in range(len(prompt_list))}
    try:
        for fut in as_completed(futs):
            idx = futs[fut]
            try:
                rec = fut.result()
            except Exception as exc:
                rec = {
                    "index": idx,
                    "ok": False,
                    "platform": provider,
                    "model": model_seq[idx] or "default",
                    "response": "",
                    "latency_s": 0.0,
                    "error": _sanitize_error(exc),
                }
            results[idx] = rec
            if on_result is not None:
                on_result(rec)
            if fail_fast and not rec.get("ok"):
                for pending in futs:
                    if not pending.done():
                        pending.cancel()
                break
    finally:
        executor.shutdown(wait=not fail_fast, cancel_futures=fail_fast)

    for idx in range(len(prompt_list)):
        if results[idx] is None:
            results[idx] = {
                "index": idx,
                "ok": False,
                "platform": provider,
                "model": model_seq[idx] or "default",
                "response": "",
                "latency_s": 0.0,
                "error": "Cancelled after fail_fast failure",
            }
    return [r for r in results if r is not None]


def main() -> int:
    parser = argparse.ArgumentParser(description="OpenAI-compatible / xAI Grok REST & SSE provider bridge")
    parser.add_argument("--provider", default="xai", help="Provider ID (xai, openai, deepseek, openrouter, stepfun, ollama, custom)")
    parser.add_argument("--status", action="store_true", help="Inspect provider readiness")
    parser.add_argument("--offline", action="store_true", help="Check environment readiness offline")
    parser.add_argument("--list-models", action="store_true", help="List built-in or live models")
    parser.add_argument("--model", default=None, help="Target model ID")
    parser.add_argument("--prompt", default=None, help="Prompt text to send")
    parser.add_argument("--no-stream", action="store_true", help="Disable SSE streaming")
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    if args.status:
        print(json.dumps(check_status(args.provider, offline=args.offline), ensure_ascii=False, indent=2))
        return 0
    if args.list_models:
        print(json.dumps(list_models(args.provider, offline=args.offline), ensure_ascii=False, indent=2))
        return 0
    if args.prompt:
        res = query(
            args.prompt,
            model=args.model,
            provider=args.provider,
            timeout=args.timeout,
            stream=not args.no_stream,
            as_dict=True,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else res["response"])
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
