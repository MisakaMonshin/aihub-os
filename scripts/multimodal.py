#!/usr/bin/env python3
"""Zero-dependency Multimodal (Vision + Image Generation) engine for AIHub-OSS."""

from __future__ import annotations

import base64
import contextlib
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union
import urllib.error
import urllib.request
import uuid

if __package__:
    from . import ledger, openai_compat_bridge, router, upstream_guard
else:
    import ledger
    import openai_compat_bridge
    import router
    import upstream_guard


CST = timezone(timedelta(hours=8))
_REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT_DIR = Path(os.environ.get("AIHUB_IMAGE_DIR") or str(ledger.DEFAULT_STATE_DIR / "generated_images"))
MAX_IMAGE_BYTES = 15 * 1024 * 1024  # 15 MB
MAX_IMAGES_PER_REQUEST = 4
MAX_GEN_COUNT = 4
_SAFE_SIZE_RE = re.compile(r"^\d{3,4}x\d{3,4}$")
_DATA_URL_RE = re.compile(
    r"^data:(image/(?:png|jpeg|jpg|gif|webp|bmp));base64,([A-Za-z0-9+/=\s]+)$",
    re.IGNORECASE,
)

_MIME_TO_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/bmp": "bmp",
}
_EXT_TO_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}

VISION_CHAINS: Dict[str, List[Tuple[str, str, Dict[str, Any]]]] = {
    "free": [("gemini", "gemini-2.5-flash", {})],
    "flash": [("openai", "gpt-4.1-mini", {}), ("gemini", "gemini-2.5-flash", {})],
    "pro": [("xai", "grok-2-vision-1212", {}), ("openai", "gpt-4.1-mini", {})],
    "flagship": [("xai", "grok-2-vision-1212", {}), ("openai", "gpt-4.1", {})],
}

IMAGE_GEN_CHAINS: Dict[str, List[Tuple[str, str, Dict[str, Any]]]] = {
    "gen": [("xai", "grok-2-image", {}), ("openai", "gpt-image-1", {})],
    "edit": [("openai", "gpt-image-1", {})],
}


def detect_image_mime(data: bytes, path_hint: Optional[str] = None) -> str:
    """Detect raster image MIME type from magic bytes; reject non-image payloads."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 4:
        raise ValueError("Empty or truncated image payload.")
    raw = bytes(data)
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith(b"BM"):
        return "image/bmp"
    hint = (path_hint or "").strip().lower()
    raise ValueError(
        f"Unsupported or unrecognized image binary header{f' ({hint})' if hint else ''}; "
        "only PNG, JPEG, GIF, WEBP, and BMP are accepted."
    )


def encode_image_input(image_ref: str, *, max_bytes: int = MAX_IMAGE_BYTES) -> Tuple[str, Dict[str, Any]]:
    """Validate and encode a local image file or data:image/...;base64 URL (blocks remote URLs for SSRF safety)."""
    if not isinstance(image_ref, str) or not image_ref.strip():
        raise ValueError("Image reference must be a non-empty string.")
    ref = image_ref.strip()
    low = ref.lower()
    if low.startswith(("http://", "https://", "ftp://", "file://")):
        raise ValueError(
            "Remote or scheme image URLs are not accepted to prevent SSRF; "
            "pass a local file path or a valid data:image/...;base64 URL."
        )
    if low.startswith("data:"):
        m = _DATA_URL_RE.match(ref)
        if not m:
            raise ValueError("Invalid data URL format; expected data:image/(png|jpeg|jpg|gif|webp|bmp);base64,...")
        b64_clean = re.sub(r"\s+", "", m.group(2))
        try:
            raw = base64.b64decode(b64_clean, validate=True)
        except Exception as exc:
            raise ValueError(f"Invalid base64 image payload: {exc}") from exc
        if len(raw) > max_bytes:
            raise ValueError(f"Decoded image exceeds {max_bytes // (1024 * 1024)}MB limit ({len(raw)} bytes).")
        mime = detect_image_mime(raw, path_hint="data_url")
        return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}", {"source": "data_url", "mime": mime, "bytes": len(raw)}

    p = Path(ref)
    if not p.is_file():
        raise FileNotFoundError(f"Image file not found: {p}")
    size = p.stat().st_size
    if size <= 0:
        raise ValueError(f"Image file is empty: {p}")
    if size > max_bytes:
        raise ValueError(f"Image file exceeds {max_bytes // (1024 * 1024)}MB limit ({size} bytes): {p}")
    raw = p.read_bytes()
    mime = detect_image_mime(raw, path_hint=p.name)
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}", {"source": str(p), "mime": mime, "bytes": len(raw)}


def validate_image_inputs(images: Sequence[str], *, max_count: int = MAX_IMAGES_PER_REQUEST) -> List[Tuple[str, Dict[str, Any]]]:
    items = [x for x in (images or []) if isinstance(x, str) and x.strip()]
    if not items:
        raise ValueError("At least 1 valid image path or data URL is required.")
    if len(items) > max_count:
        raise ValueError(f"Too many images ({len(items)}); maximum is {max_count}.")
    return [encode_image_input(item) for item in items]


def _resolve_output_path(output_dir: Optional[Union[str, Path]], filename: Optional[str], ext: str, idx: int, prompt: str) -> Path:
    out_root = Path(output_dir).resolve() if output_dir else DEFAULT_OUTPUT_DIR.resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    clean_ext = ext.lstrip(".").lower() or "png"
    if filename is not None:
        raw_name = str(filename).strip()
        if not raw_name or "\x00" in raw_name or "/" in raw_name or "\\" in raw_name or ".." in raw_name or ":" in raw_name:
            raise ValueError(f"Unsafe output filename rejected: {filename!r}")
        p = Path(raw_name)
        stem = p.stem if p.suffix.lower() in _EXT_TO_MIME else raw_name
        suffix = p.suffix.lower() if p.suffix.lower() in _EXT_TO_MIME else f".{clean_ext}"
        candidate = f"{stem}{f'_{idx + 1}' if idx > 0 else ''}{suffix}"
    else:
        ts = datetime.now(CST).strftime("%Y%m%d_%H%M%S")
        slug = re.sub(r"[^A-Za-z0-9_-]+", "_", (prompt or "image").strip())[:24].strip("_") or "image"
        candidate = f"{slug}_{ts}_{uuid.uuid4().hex[:6]}{f'_{idx + 1}' if idx > 0 else ''}.{clean_ext}"
    target = (out_root / candidate).resolve()
    if target.parent != out_root:
        raise ValueError(f"Resolved path escapes output directory: {target}")
    return target


def _write_bytes_atomic(target: Path, data: bytes) -> None:
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            with contextlib.suppress(OSError):
                tmp.unlink()


def _openai_vision(platform: str, model: str, prompt: str, encoded: List[Tuple[str, Dict[str, Any]]], timeout: int) -> Dict[str, Any]:
    cfg = openai_compat_bridge.resolve_provider_config(platform)
    api_key = openai_compat_bridge.resolve_secret_key(platform)
    if cfg["requires_key"] and not api_key:
        raise RuntimeError(f"Provider '{platform}' requires {cfg['env_key']}.")
    content_blocks: List[Dict[str, Any]] = [{"type": "text", "text": prompt}]
    for url, _ in encoded:
        content_blocks.append({"type": "image_url", "image_url": {"url": url}})
    payload = {"model": model, "messages": [{"role": "user", "content": content_blocks}]}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{cfg['base_url']}/chat/completions",
        data=body,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    text = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    if not text:
        raise RuntimeError(f"{platform}:{model} vision returned empty response.")
    return {"ok": True, "platform": platform, "model": model, "response": text, "usage": data.get("usage") or {}}


def _gemini_vision(model: str, prompt: str, encoded: List[Tuple[str, Dict[str, Any]]], timeout: int) -> Dict[str, Any]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured.")
    parts: List[Dict[str, Any]] = [{"text": prompt}]
    for data_url, meta in encoded:
        parts.append({"inlineData": {"mimeType": meta["mime"], "data": data_url.split(",", 1)[1]}})
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    req = urllib.request.Request(
        url,
        data=json.dumps({"contents": [{"parts": parts}]}).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    cands = data.get("candidates") or []
    txt_parts = [p.get("text", "") for p in ((cands[0].get("content") or {}).get("parts") or [])] if cands else []
    text = "\n".join(x for x in txt_parts if x).strip()
    if not text:
        raise RuntimeError(f"gemini:{model} vision returned empty response.")
    return {"ok": True, "platform": "gemini", "model": model, "response": text, "usage": data.get("usageMetadata") or {}}


def vision_query(
    prompt: str,
    images: Sequence[str],
    *,
    tier: str = "pro",
    platform: Optional[str] = None,
    model: Optional[str] = None,
    timeout: int = 120,
    caller: str = "cli",
    tag: Optional[str] = None,
    state_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("'prompt' must be a non-empty string.")
    encoded = validate_image_inputs(images)
    norm_tier = router.normalize_tier(tier)
    if platform:
        plat = platform.strip().lower()
        default_model = next((m for chain in [VISION_CHAINS[norm_tier], *VISION_CHAINS.values()] for p, m, _ in chain if p == plat), None)
        if not model and not default_model:
            raise ValueError(f"No vision model registered for platform {plat!r}.")
        candidates = [(plat, model or default_model)]
    else:
        candidates = [(p, model or m) for p, m, _ in VISION_CHAINS[norm_tier]]

    errors: List[str] = []
    for plat, mod in candidates:
        t0 = time.perf_counter()
        accounted = False
        try:
            accounted = True
            res = router.guarded_call(plat, mod, prompt, lambda plat=plat, mod=mod: _gemini_vision(mod, prompt, encoded, timeout) if plat == "gemini" else _openai_vision(plat, mod, prompt, encoded, timeout), caller=caller, state_dir=state_dir, record_success=False)
            accounted = False
            res["latency_s"] = round(time.perf_counter() - t0, 3)
            with contextlib.suppress(OSError):
                ledger.record_call(caller=caller, tier=f"vision:{norm_tier}", platform=plat, model=mod, ok=True, latency_s=res["latency_s"], prompt_chars=len(prompt), response_chars=len(res["response"]), cost_credits=0.0 if router._reported_credit_amount(res) is None else router._reported_credit_amount(res), credits_source=(str(res.get("credits_source") or "").strip() or (None if router._reported_credit_amount(res) is not None else ledger.CREDITS_NOT_REPORTED)), tag=tag, state_dir=state_dir)
            return res
        except Exception as exc:
            if not accounted:
                with contextlib.suppress(OSError):
                    ledger.record_call(caller=caller, tier=f"vision:{norm_tier}", platform=plat, model=mod, ok=False, latency_s=round(time.perf_counter() - t0, 3), error=upstream_guard.redact_sensitive(str(exc)), tag=tag, state_dir=state_dir)
            errors.append(f"{plat}:{mod} -> {upstream_guard.redact_sensitive(str(exc))}")
    raise RuntimeError("All vision routes failed: " + "; ".join(errors))


def generate_image(
    prompt: str,
    *,
    images: Optional[Sequence[str]] = None,
    size: str = "1024x1024",
    n: int = 1,
    output_dir: Optional[Union[str, Path]] = None,
    filename: Optional[str] = None,
    platform: Optional[str] = None,
    model: Optional[str] = None,
    timeout: int = 120,
    caller: str = "cli",
    tag: Optional[str] = None,
    state_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("'prompt' must be a non-empty string.")
    if not _SAFE_SIZE_RE.match(str(size or "1024x1024")):
        raise ValueError(f"Invalid size '{size}'; expected WxH like '1024x1024'.")
    count = max(1, min(MAX_GEN_COUNT, int(n or 1)))
    if platform and platform.strip().lower() == "gemini":
        raise NotImplementedError("Gemini image generation is not supported.")
    if images:
        raise NotImplementedError("Image editing is not supported; input images cannot be ignored.")
    mode = "edit" if images else "gen"
    if platform:
        plat = platform.strip().lower()
        default_model = next(
            (m for chain in [IMAGE_GEN_CHAINS[mode], *IMAGE_GEN_CHAINS.values()] for p, m, _ in chain if p == plat),
            None,
        )
        if not model and not default_model:
            raise ValueError(f"No image model registered for platform {plat!r}.")
        candidates = [(plat, model or default_model)]
    else:
        candidates = [(p, model or m) for p, m, _ in IMAGE_GEN_CHAINS[mode]]

    errors: List[str] = []
    for plat, mod in candidates:
        t0 = time.perf_counter()
        accounted = False
        try:
            cfg = openai_compat_bridge.resolve_provider_config(plat)
            api_key = openai_compat_bridge.resolve_secret_key(plat)
            if cfg["requires_key"] and not api_key:
                raise RuntimeError(f"Provider '{plat}' requires {cfg['env_key']}.")
            body = json.dumps({"model": mod, "prompt": prompt, "n": count, "size": size, "response_format": "b64_json"}).encode("utf-8")
            req = urllib.request.Request(
                f"{cfg['base_url']}/images/generations",
                data=body,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                method="POST",
            )
            def send():
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return json.loads(resp.read().decode("utf-8", errors="replace"))
            accounted = True
            data = router.guarded_call(plat, mod, prompt, send, caller=caller, state_dir=state_dir, record_success=False)
            accounted = False
            saved_paths: List[str] = []
            for idx, item in enumerate(data.get("data") or []):
                b64 = item.get("b64_json")
                if not b64:
                    continue
                raw = base64.b64decode(b64)
                mime = detect_image_mime(raw)
                target = _resolve_output_path(output_dir, filename, _MIME_TO_EXT.get(mime, "png"), idx, prompt)
                _write_bytes_atomic(target, raw)
                saved_paths.append(str(target))
            if not saved_paths:
                raise RuntimeError(f"{plat}:{mod} returned no binary images.")
            lat = round(time.perf_counter() - t0, 3)
            with contextlib.suppress(OSError):
                ledger.record_call(caller=caller, tier=f"image:{mode}", platform=plat, model=mod, ok=True, latency_s=lat, prompt_chars=len(prompt), response_chars=len(saved_paths), credits_source=ledger.CREDITS_NOT_REPORTED, tag=tag, state_dir=state_dir)
            return {"ok": True, "platform": plat, "model": mod, "files": saved_paths, "latency_s": lat}
        except Exception as exc:
            safe = upstream_guard.redact_sensitive(str(exc))
            if not accounted:
                with contextlib.suppress(OSError):
                    ledger.record_call(caller=caller, tier=f"image:{mode}", platform=plat, model=mod, ok=False, latency_s=round(time.perf_counter() - t0, 3), error=safe, tag=tag, state_dir=state_dir)
            errors.append(f"{plat}:{mod} -> {safe}")
    raise RuntimeError("All image generation routes failed: " + "; ".join(errors))


def multimodal_status() -> Dict[str, Any]:
    return {
        "xai": openai_compat_bridge.check_status("xai", offline=True),
        "openai": openai_compat_bridge.check_status("openai", offline=True),
        "gemini_api_key_configured": bool(os.environ.get("GEMINI_API_KEY", "").strip()),
        "default_output_dir": str(DEFAULT_OUTPUT_DIR),
    }
