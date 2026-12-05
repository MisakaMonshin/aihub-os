#!/usr/bin/env python3
"""
StepCode / StepFun OpenAI-Compatible REST Bridge for AIHub-OSS
==============================================================
Zero-dependency Python 3.12 client using `STEP_API_KEY` / `STEP_BASE_URL`
(with optional fallback to standard `~/.stepcode/auth.json` if present).
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import random
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence
import urllib.error
import urllib.request


DEFAULT_MODEL = "step-5"
DEFAULT_CONCURRENCY = 4
MAX_CONCURRENCY = 5

STEP_ENDPOINTS: Dict[str, str] = {
    "cn": "https://api.stepfun.com/v1",
    "global": "https://api.stepfun.ai/v1",
}

BUILTIN_MODELS: Dict[str, Dict[str, Any]] = {
    "step-5": {
        "id": "step-5",
        "name": "Step 5",
        "context_length": 1024000,
        "max_output_tokens": 64000,
        "vision": True,
        "reasoning": True,
        "supported_efforts": ["low", "medium", "high", "xhigh", "max"],
        "default_effort": "high",
    },
    "step-3.7-flash": {
        "id": "step-3.7-flash",
        "name": "Step 3.7 Flash",
        "context_length": 262144,
        "max_output_tokens": 262144,
        "vision": True,
        "reasoning": True,
        "supported_efforts": ["low", "medium", "high"],
        "default_effort": "high",
    },
    "step-3.5-flash": {
        "id": "step-3.5-flash",
        "name": "Step 3.5 Flash",
        "context_length": 262144,
        "max_output_tokens": 262144,
        "vision": False,
        "reasoning": True,
        "supported_efforts": ["low", "medium", "high"],
        "default_effort": "high",
    },
}

MODEL_ALIASES: Dict[str, str] = {
    "auto": "step-5",
    "default": "step-5",
    "pro": "step-5",
    "flagship": "step-5",
    "step": "step-5",
    "step5": "step-5",
    "step-5": "step-5",
    "stepcode/step-5": "step-5",
    "flash": "step-3.7-flash",
    "step3.7": "step-3.7-flash",
    "step-3.7-flash": "step-3.7-flash",
    "fast": "step-3.5-flash",
    "free": "step-3.5-flash",
    "step3.5": "step-3.5-flash",
    "step-3.5-flash": "step-3.5-flash",
}


def get_stepcode_home() -> Path:
    env_home = os.environ.get("STEPCODE_HOME", "").strip()
    return Path(env_home) if env_home else (Path.home() / ".stepcode")


def normalize_model(model: Optional[str]) -> str:
    raw = str(model or "").strip()
    if not raw:
        return DEFAULT_MODEL
    low = raw.lower()
    if low in MODEL_ALIASES:
        return MODEL_ALIASES[low]
    if "/" in raw:
        prefix, rest = raw.split("/", 1)
        if prefix.strip().lower() in ("stepcode", "step", "step-api", "stepfun"):
            r_low = rest.strip().lower()
            return MODEL_ALIASES.get(r_low, rest.strip() or DEFAULT_MODEL)
    return raw


def _clamp_reasoning_effort(model_id: str, effort: Optional[str]) -> Optional[str]:
    if effort is None:
        return None
    val = str(effort).strip().lower()
    if not val or val in ("off", "none"):
        return None
    spec = BUILTIN_MODELS.get(model_id)
    supported = spec.get("supported_efforts") if spec else None
    if not supported or val in supported:
        return val
    if val in ("xhigh", "max") and "high" in supported:
        return "high"
    if val == "minimal" and "low" in supported:
        return "low"
    return spec.get("default_effort", supported[-1]) if spec else val


def load_config(*, home_dir: Optional[Path] = None, include_secrets: bool = False) -> Dict[str, Any]:
    """Resolve StepFun configuration from environment variables or optional `~/.stepcode/auth.json`."""
    home = Path(home_dir) if home_dir is not None else get_stepcode_home()
    auth_path = home / "auth.json"
    step_auth: Dict[str, Any] = {}
    if auth_path.is_file():
        try:
            loaded = json.loads(auth_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("step"), dict):
                step_auth = loaded["step"]
        except Exception:
            pass

    env_key = os.environ.get("STEP_API_KEY", "").strip() or os.environ.get("STEPFUN_API_KEY", "").strip()
    api_key = env_key or str(step_auth.get("access") or "").strip()
    region = "global" if os.environ.get("STEP_REGION", "").strip().lower() == "global" else "cn"
    env_base = os.environ.get("STEP_BASE_URL", "").strip()
    base_url = env_base.rstrip("/") if env_base else STEP_ENDPOINTS[region]
    if env_base and not base_url.endswith("/v1"):
        base_url = f"{base_url}/v1"

    out: Dict[str, Any] = {
        "ready": bool(api_key),
        "region": region,
        "api_base_url": base_url,
        "default_model": DEFAULT_MODEL,
        "has_api_key": bool(api_key),
    }
    if include_secrets:
        out["_api_key"] = api_key
    return out


def check_status(*, offline: bool = True) -> Dict[str, Any]:
    cfg = load_config(include_secrets=False)
    models = [m["id"] for m in BUILTIN_MODELS.values()]
    return {
        "platform": "stepcode",
        "status": "ready" if cfg["ready"] else "missing_api_key",
        "ready": cfg["ready"],
        "api_base_url": cfg["api_base_url"],
        "default_model": cfg["default_model"],
        "has_api_key": cfg["has_api_key"],
        "available_models": models,
        "offline": offline,
    }


def list_models(*, offline: bool = False, timeout: int = 8) -> List[Dict[str, Any]]:
    if offline:
        return [dict(v) for v in BUILTIN_MODELS.values()]
    cfg = load_config(include_secrets=True)
    api_key = cfg.get("_api_key") or ""
    if not api_key:
        return [dict(v) for v in BUILTIN_MODELS.values()]
    req = urllib.request.Request(
        f"{cfg['api_base_url']}/models",
        headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        rows = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(rows, list) and rows:
            return [
                dict(BUILTIN_MODELS[item["id"]], live_listed=True)
                if item.get("id") in BUILTIN_MODELS
                else {"id": str(item.get("id")), "name": str(item.get("id")), "live_listed": True}
                for item in rows
                if isinstance(item, dict) and item.get("id")
            ]
    except Exception:
        pass
    return [dict(v) for v in BUILTIN_MODELS.values()]


def query(
    prompt: str,
    model: Optional[str] = None,
    *,
    timeout: int = 120,
    reasoning_effort: Optional[str] = None,
    system_prompt: Optional[str] = None,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    return_usage: bool = False,
    as_dict: bool = False,
    **kwargs: Any,
) -> Any:
    want_dict = bool(return_usage or as_dict)
    cfg = load_config(include_secrets=True)
    api_key = str(cfg.get("_api_key") or "").strip()
    if not api_key:
        raise RuntimeError("StepCode API key not found (set STEP_API_KEY).")

    model_id = normalize_model(model or cfg.get("default_model"))
    eff_effort = _clamp_reasoning_effort(model_id, reasoning_effort)
    messages: List[Dict[str, str]] = []
    if system_prompt and str(system_prompt).strip():
        messages.append({"role": "system", "content": str(system_prompt).strip()})
    messages.append({"role": "user", "content": str(prompt)})

    payload: Dict[str, Any] = {"model": model_id, "messages": messages}
    if eff_effort:
        payload["reasoning_effort"] = eff_effort
    if max_tokens is not None and int(max_tokens) > 0:
        payload["max_tokens"] = int(max_tokens)
    if temperature is not None:
        payload["temperature"] = float(temperature)

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    t0 = time.perf_counter()
    deadline = time.monotonic() + max(1.0, float(timeout))
    raw = ""
    max_attempts = 3
    for attempt in range(max_attempts):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(f"StepCode request timed out after {timeout}s ({model_id}).")
        req = urllib.request.Request(
            f"{cfg['api_base_url']}/chat/completions",
            data=body,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=max(1.0, remaining)) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            break
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace").strip()[:300]
            if exc.code == 429 and attempt < max_attempts - 1:
                delay = 0.6 * (2 ** attempt) + random.uniform(0.05, 0.35)
                if time.monotonic() + delay < deadline:
                    time.sleep(delay)
                    continue
            raise RuntimeError(f"StepCode HTTP {exc.code}: {err_body}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < max_attempts - 1 and (deadline - time.monotonic()) > 1.0:
                time.sleep(0.6 * (2 ** attempt))
                continue
            raise RuntimeError(f"StepCode connection error: {exc}") from exc

    data = json.loads(raw)
    msg = (data.get("choices") or [{}])[0].get("message") or {}
    text = str(msg.get("content") or msg.get("reasoning_content") or "").strip()
    if not text:
        raise RuntimeError(f"StepCode returned empty response ({model_id}).")

    latency_s = round(time.perf_counter() - t0, 3)
    if not want_dict:
        return text
    return {
        "ok": True,
        "platform": "stepcode",
        "model": str(data.get("model") or model_id),
        "result": text,
        "response": text,
        "usage": data.get("usage") or {},
        "latency_s": latency_s,
    }


def batch_query(
    prompts: Iterable[str],
    model: str = DEFAULT_MODEL,
    reasoning_effort: Optional[str] = None,
    max_concurrency: int = DEFAULT_CONCURRENCY,
    timeout: int = 120,
    models: Optional[Sequence[Optional[str]]] = None,
    reasoning_efforts: Optional[Sequence[Optional[str]]] = None,
    fail_fast: bool = False,
    on_result: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> List[Dict[str, Any]]:
    prompt_list = list(prompts)
    if not prompt_list:
        return []
    workers = max(1, min(MAX_CONCURRENCY, int(max_concurrency or DEFAULT_CONCURRENCY), len(prompt_list)))
    model_list = list(models) if (models and len(models) == len(prompt_list)) else [model] * len(prompt_list)
    effort_list = (
        list(reasoning_efforts)
        if (reasoning_efforts and len(reasoning_efforts) == len(prompt_list))
        else [reasoning_effort] * len(prompt_list)
    )
    results: List[Optional[Dict[str, Any]]] = [None] * len(prompt_list)

    def _run_one(idx: int) -> Dict[str, Any]:
        t0 = time.perf_counter()
        target_model = normalize_model(model_list[idx] or model)
        try:
            res = query(prompt_list[idx], model=target_model, timeout=timeout, reasoning_effort=effort_list[idx], as_dict=True)
            res["index"] = idx
            return res
        except Exception as exc:
            return {
                "index": idx,
                "ok": False,
                "platform": "stepcode",
                "model": target_model,
                "response": "",
                "latency_s": round(time.perf_counter() - t0, 3),
                "error": str(exc)[:300],
            }

    executor = ThreadPoolExecutor(max_workers=workers)
    futs = {executor.submit(_run_one, idx): idx for idx in range(len(prompt_list))}
    try:
        for fut in as_completed(futs):
            idx = futs[fut]
            rec = fut.result()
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
                "platform": "stepcode",
                "model": normalize_model(model_list[idx] or model),
                "response": "",
                "latency_s": 0.0,
                "error": "Cancelled after fail_fast failure",
            }
    return [r for r in results if r is not None]


def main() -> int:
    parser = argparse.ArgumentParser(description="StepCode / StepFun API Bridge")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--list-models", action="store_true")
    parser.add_argument("--model", default=None)
    parser.add_argument("--prompt", default=None)
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    if args.status:
        print(json.dumps(check_status(offline=args.offline), ensure_ascii=False, indent=2))
        return 0
    if args.list_models:
        print(json.dumps(list_models(offline=args.offline), ensure_ascii=False, indent=2))
        return 0
    if args.prompt:
        res = query(args.prompt, model=args.model, timeout=args.timeout, as_dict=True)
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else res["response"])
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
