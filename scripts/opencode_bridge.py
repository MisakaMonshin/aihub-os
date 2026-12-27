"""OpenCode CLI headless bridge for AIHub (`opencode-cli.exe run --format json`)."""

from __future__ import annotations

import argparse
import contextlib
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_MODEL = "opencode/deepseek-v4.1-flash-free"
_CMDLINE_SAFE_LIMIT = 32000  # Windows CreateProcessW lpCommandLine hard ceiling is 32767 UTF-16 chars.

KNOWN_MODELS: List[Dict[str, Any]] = [
    {
        "id": "opencode/deepseek-v4.1-flash-free",
        "name": "DeepSeek V4.1 Flash (Free)",
        "tier": "flash",
        "cost": 0.0,
        "status": "verified_free",
        "note": "Primary 0x free DeepSeek V4.1 Flash via OpenCode",
    },
    {
        "id": "opencode/hy4-flash-free",
        "name": "Hunyuan 4 Flash (Free)",
        "tier": "flash",
        "cost": 0.0,
        "status": "verified_free",
        "note": "0x free Hunyuan 4 Flash via OpenCode",
    },
    {
        "id": "opencode/mimo-v2.6-flash-free",
        "name": "MiMo v2.6 Flash (Free)",
        "tier": "flash",
        "cost": 0.0,
        "status": "listed_free",
        "note": "Listed 0x free fallback model in OpenCode",
    },
    {
        "id": "opencode/glm-5.3-flash-free",
        "name": "GLM-5.3 Flash (Free)",
        "tier": "flash",
        "cost": 0.0,
        "status": "known_no_route",
        "note": "Listed by CLI, but live smoke returned provider.no-route; avoid as default",
    },
]

MODEL_ALIASES: Dict[str, str] = {
    "auto": "opencode/deepseek-v4.1-flash-free",
    "default": "opencode/deepseek-v4.1-flash-free",
    "free": "opencode/deepseek-v4.1-flash-free",
    "flash": "opencode/deepseek-v4.1-flash-free",
    "deepseek": "opencode/deepseek-v4.1-flash-free",
    "deepseek-flash": "opencode/deepseek-v4.1-flash-free",
    "deepseek-v4.1-flash": "opencode/deepseek-v4.1-flash-free",
    "deepseek-v4.1-flash-free": "opencode/deepseek-v4.1-flash-free",
    "hy4": "opencode/hy4-flash-free",
    "hy4flash": "opencode/hy4-flash-free",
    "hy4-flash": "opencode/hy4-flash-free",
    "hy4flash-free": "opencode/hy4-flash-free",
    "hy4-flash-free": "opencode/hy4-flash-free",
    "hunyuan4": "opencode/hy4-flash-free",
    "hunyuan4-flash": "opencode/hy4-flash-free",
    "mimo": "opencode/mimo-v2.6-flash-free",
    "mimo-v2.6-flash": "opencode/mimo-v2.6-flash-free",
    "mimo-v2.6-flash-free": "opencode/mimo-v2.6-flash-free",
    "glm-5.3-flash": "opencode/glm-5.3-flash-free",
    "glm-5.3-flash-free": "opencode/glm-5.3-flash-free",
}


def _parse_version_tuple(version_str: str) -> Tuple[int, ...]:
    """Parse leading semantic version digits for sorting CLI directories."""
    head = (version_str or "").strip().split("-", 1)[0]
    nums = re.findall(r"\d+", head)
    return tuple(int(n) for n in nums) if nums else (0,)


def _extract_version_from_path(cli_bin: Optional[str]) -> Optional[str]:
    """Extract version string from Roaming desktop CLI folder if present."""
    if not cli_bin:
        return None
    parent = os.path.basename(os.path.dirname(cli_bin))
    if re.search(r"\d+\.\d+", parent):
        return parent.split("-", 1)[0]
    return None


def resolve_cli_bin() -> Optional[str]:
    """Locate opencode-cli.exe on PATH, Roaming versioned CLI dirs, or LocalAppData."""
    for name in ("opencode-cli", "opencode-cli.exe", "opencode"):
        found = shutil.which(name)
        if found and os.path.isfile(found):
            return found

    appdata = os.environ.get("APPDATA") or os.path.expanduser(r"~\AppData\Roaming")
    roaming_pattern = os.path.join(appdata, "ai.opencode.desktop", "cli", "*", "opencode-cli.exe")
    candidates = [p for p in glob.glob(roaming_pattern) if os.path.isfile(p)]
    if candidates:
        candidates.sort(
            key=lambda p: _parse_version_tuple(os.path.basename(os.path.dirname(p))),
            reverse=True,
        )
        return candidates[0]

    localappdata = os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local")
    fallback = os.path.join(localappdata, "Programs", "ai.opencode.desktop", "resources", "opencode-cli.exe")
    if os.path.isfile(fallback):
        return fallback
    return None


def _subprocess_kwargs() -> Dict[str, Any]:
    """Return Windows-safe subprocess kwargs with hidden console window."""
    kwargs: Dict[str, Any] = {}
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env["NO_COLOR"] = "1"
    env.pop("FORCE_COLOR", None)
    env.pop("CLICOLOR_FORCE", None)
    kwargs["env"] = env
    return kwargs


def _config_and_auth_paths() -> Tuple[str, List[str]]:
    """Return OpenCode config path and candidate auth.json paths (existence-checked only)."""
    userprofile = os.path.expanduser("~")
    config_path = os.path.join(userprofile, ".config", "opencode", "opencode.jsonc")
    if not os.path.isfile(config_path):
        alt_json = os.path.join(userprofile, ".config", "opencode", "opencode.json")
        if os.path.isfile(alt_json):
            config_path = alt_json

    local_share = os.path.join(userprofile, ".local", "share", "opencode", "auth.json")
    appdata = os.environ.get("APPDATA") or os.path.join(userprofile, "AppData", "Roaming")
    roaming_auth = os.path.join(appdata, "opencode", "auth.json")
    return config_path, [local_share, roaming_auth]


def resolve_model_id(model: Optional[str] = None) -> str:
    """Resolve user-friendly alias or bare model ID to canonical `provider/model`."""
    if not model:
        return DEFAULT_MODEL
    raw = str(model).strip()
    if not raw:
        return DEFAULT_MODEL

    key = raw.lower()
    if key in MODEL_ALIASES:
        return MODEL_ALIASES[key]

    known_by_lower = {m["id"].lower(): m["id"] for m in KNOWN_MODELS}
    if key in known_by_lower:
        return known_by_lower[key]
    if f"opencode/{key}" in known_by_lower:
        return known_by_lower[f"opencode/{key}"]

    return raw if "/" in raw else f"opencode/{raw}"


def list_models(offline: bool = True, timeout: int = 15) -> List[Dict[str, Any]]:
    """Return available OpenCode models from built-in metadata and optional live CLI."""
    known_map: Dict[str, Dict[str, Any]] = {m["id"]: dict(m) for m in KNOWN_MODELS}
    if offline:
        return [dict(m) for m in KNOWN_MODELS]

    cli_bin = resolve_cli_bin()
    if not cli_bin:
        return [dict(m) for m in KNOWN_MODELS]

    try:
        proc = subprocess.run(
            [cli_bin, "models"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **_subprocess_kwargs(),
        )
        if proc.returncode != 0:
            return [dict(m) for m in KNOWN_MODELS]

        merged: List[Dict[str, Any]] = []
        seen = set()
        for line in proc.stdout.splitlines():
            mid = line.strip()
            if not mid or " " in mid or "/" not in mid:
                continue
            seen.add(mid)
            if mid in known_map:
                item = dict(known_map[mid])
                item["live_listed"] = True
                merged.append(item)
            else:
                merged.append(
                    {
                        "id": mid,
                        "name": mid.split("/", 1)[-1],
                        "tier": "flash" if "flash" in mid.lower() else "standard",
                        "cost": 0.0 if mid.endswith("-free") else None,
                        "status": "listed_free" if mid.endswith("-free") else "listed",
                        "live_listed": True,
                    }
                )
        if merged:
            # Keep known verified/broken annotations sorted before extra models.
            order = {m["id"]: idx for idx, m in enumerate(KNOWN_MODELS)}
            merged.sort(key=lambda item: (order.get(item["id"], 999), item["id"]))
            return merged
    except (OSError, subprocess.TimeoutExpired):
        pass

    return [dict(m) for m in KNOWN_MODELS]


def check_status(offline: bool = True) -> Dict[str, Any]:
    """Inspect local OpenCode CLI availability without calling hanging `auth list`."""
    cli_bin = resolve_cli_bin()
    version = _extract_version_from_path(cli_bin)
    config_path, auth_paths = _config_and_auth_paths()
    auth_present = any(os.path.isfile(p) for p in auth_paths)

    if not offline and cli_bin and not version:
        try:
            proc = subprocess.run(
                [cli_bin, "--version"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                **_subprocess_kwargs(),
            )
            if proc.returncode == 0 and proc.stdout.strip():
                version = proc.stdout.strip().splitlines()[-1].strip()
        except (OSError, subprocess.TimeoutExpired):
            pass

    models = list_models(offline=offline)
    free_models = [m["id"] for m in models if m.get("status") in ("verified_free", "listed_free")]
    broken_models = [m["id"] for m in models if m.get("status") == "known_no_route"]

    return {
        "platform": "opencode",
        "installed": bool(cli_bin),
        "ready": bool(cli_bin),
        "cli_bin": cli_bin,
        "version": version,
        "config_path": config_path,
        "config_exists": os.path.isfile(config_path),
        "auth_present": auth_present,
        "auth_required_for_free": False,
        "default_model": DEFAULT_MODEL,
        "free_models": free_models,
        "broken_models": broken_models,
        "models_count": len(models),
        "offline": offline,
    }


def _extract_ndjson_result(stdout_raw: str) -> Dict[str, Any]:
    """Parse OpenCode `--format json` NDJSON stream into text, tokens, cost, and errors."""
    text_parts: List[str] = []
    errors: List[str] = []
    total_cost = 0.0
    saw_cost = False
    tokens: Dict[str, Any] = {}
    finish_reason: Optional[str] = None
    event_count = 0

    for raw_line in (stdout_raw or "").splitlines():
        line = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", raw_line).strip()
        if not line or not line.startswith("{"):
            continue
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(evt, dict):
            continue

        event_count += 1
        etype = evt.get("type")
        part = evt.get("part") if isinstance(evt.get("part"), dict) else {}

        if etype == "text":
            txt = part.get("text") if part else evt.get("text")
            if isinstance(txt, str) and txt:
                text_parts.append(txt)
        elif etype == "step_finish":
            if "cost" in part and part.get("cost") is not None and not isinstance(part.get("cost"), bool):
                try:
                    total_cost += float(part.get("cost"))
                    saw_cost = True
                except (TypeError, ValueError):
                    pass
            if isinstance(part.get("tokens"), dict):
                tokens = part["tokens"]
            if part.get("reason"):
                finish_reason = str(part["reason"])
        elif etype == "error":
            err = evt.get("error") if isinstance(evt.get("error"), dict) else {}
            err_type = err.get("type") or err.get("name") or evt.get("name") or "opencode_error"
            data = err.get("data") if isinstance(err.get("data"), dict) else {}
            err_msg = err.get("message") or data.get("message") or json.dumps(err or evt, ensure_ascii=False)
            errors.append(f"{err_type}: {err_msg}")

    response_text = "\n".join(p.strip() for p in text_parts if p.strip()).strip()
    return {
        "response": response_text,
        "cost": total_cost if saw_cost else None,
        "tokens": tokens,
        "finish_reason": finish_reason,
        "errors": errors,
        "event_count": event_count,
    }


def _kill_process_tree(proc_h: Any) -> None:
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc_h.pid), "/T", "/F"],
                capture_output=True,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass
    else:
        try:
            proc_h.kill()
        except Exception:
            pass


def _is_streaming_proc(proc_h: Any) -> bool:
    if type(proc_h).__module__.startswith("unittest.mock"):
        return False
    stdout_obj = getattr(proc_h, "stdout", None)
    return stdout_obj is not None and callable(getattr(stdout_obj, "readline", None))


def _stream_ndjson_process(proc_h: Any, timeout: int, started_mono: float) -> Tuple[int, str, str, Optional[float], Optional[float]]:
    """Read NDJSON lines from streaming stdout while capturing real TTFT and enforcing timeout."""
    timed_out = threading.Event()

    def _on_timeout() -> None:
        timed_out.set()
        _kill_process_tree(proc_h)
        for stream_name in ("stdout", "stderr"):
            st = getattr(proc_h, stream_name, None)
            if st is not None:
                with contextlib.suppress(Exception):
                    st.close()

    timer = threading.Timer(max(0.5, float(timeout)), _on_timeout)
    timer.daemon = True
    timer.start()

    stderr_chunks: List[str] = []

    def _drain_stderr() -> None:
        st_err = getattr(proc_h, "stderr", None)
        if st_err is None:
            return
        try:
            stderr_chunks.append(st_err.read() or "")
        except Exception:
            pass

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()

    lines: List[str] = []
    first_token_mono: Optional[float] = None
    chunk_events = 0
    try:
        stdout_obj = proc_h.stdout
        while True:
            raw_line = stdout_obj.readline()
            if not raw_line:
                break
            lines.append(raw_line)
            clean = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", raw_line).strip()
            if clean.startswith("{"):
                try:
                    evt = json.loads(clean)
                except json.JSONDecodeError:
                    evt = None
                if isinstance(evt, dict) and evt.get("type") in ("text", "reasoning"):
                    part = evt.get("part") if isinstance(evt.get("part"), dict) else {}
                    txt = part.get("text") if part else evt.get("text")
                    if isinstance(txt, str) and txt.strip():
                        chunk_events += 1
                        if first_token_mono is None:
                            first_token_mono = time.monotonic()
    except (OSError, ValueError):
        pass
    finally:
        timer.cancel()

    end_mono = time.monotonic()
    with contextlib.suppress(Exception):
        proc_h.wait(timeout=5)
    err_thread.join(timeout=2)

    if timed_out.is_set():
        raise subprocess.TimeoutExpired(getattr(proc_h, "args", "opencode"), timeout)

    # OpenCode `--format json` typically emits a single message-complete JSON block rather than token deltas.
    is_true_stream = chunk_events >= 2 and first_token_mono is not None and (end_mono - first_token_mono) >= 0.6
    ttft_ms = round((first_token_mono - started_mono) * 1000.0, 1) if is_true_stream else None
    gen_s = round(end_mono - first_token_mono, 3) if is_true_stream else None
    return proc_h.returncode or 0, "".join(lines), "".join(stderr_chunks), ttft_ms, gen_s, chunk_events


def query(
    prompt: str,
    model: Optional[str] = None,
    cwd: Optional[str] = None,
    timeout: int = 120,
) -> Dict[str, Any]:
    """Run a headless prompt through `opencode-cli.exe run --archived --standalone --format json`."""
    cli_bin = resolve_cli_bin()
    if not cli_bin:
        raise FileNotFoundError("OpenCode CLI (`opencode-cli.exe`) not found on PATH or desktop paths.")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("OpenCode prompt must be a non-empty string.")

    resolved_model = resolve_model_id(model)
    base_cmd = [
        cli_bin,
        "run",
        "--archived",
        "--standalone",
        "--format",
        "json",
        "-m",
        resolved_model,
    ]
    run_cwd = cwd if (cwd and os.path.isdir(cwd)) else None

    tmp_path: Optional[str] = None
    proc_h: Optional[subprocess.Popen] = None
    started = time.time()
    started_mono = time.monotonic()
    ttft_ms: Optional[float] = None
    gen_s: Optional[float] = None
    chunk_events = 0
    try:
        needs_file = prompt.lstrip().startswith("-") or (
            os.name == "nt"
            and len(subprocess.list2cmdline(base_cmd + [prompt]).encode("utf-16-le")) // 2 > _CMDLINE_SAFE_LIMIT
        )
        if needs_file:
            fd, tmp_path = tempfile.mkstemp(prefix="aihub-opencode-", suffix=".md")
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(prompt)
            cmd = base_cmd + [
                "--file",
                tmp_path,
                "Follow the complete instructions in the attached file carefully.",
            ]
        else:
            cmd = base_cmd + [prompt]

        proc_h = subprocess.Popen(
            cmd,
            cwd=run_cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **_subprocess_kwargs(),
        )
        used_streaming = _is_streaming_proc(proc_h)
        try:
            if used_streaming:
                rc, out, err, ttft_ms, gen_s, chunk_events = _stream_ndjson_process(proc_h, timeout, started_mono)
                proc = subprocess.CompletedProcess(cmd, rc, out, err)
            else:
                out, err = proc_h.communicate(timeout=timeout)
                proc = subprocess.CompletedProcess(cmd, proc_h.returncode, out, err)
        except subprocess.TimeoutExpired as exc:
            _kill_process_tree(proc_h)
            try:
                if used_streaming:
                    proc_h.wait(timeout=3)
                else:
                    proc_h.communicate(timeout=5)
            except Exception:
                pass
            raise RuntimeError(f"OpenCode CLI timed out after {timeout}s (model={resolved_model}).") from exc
    except OSError as exc:
        raise RuntimeError(
            f"Failed to launch OpenCode CLI (model={resolved_model}): {exc}"
        ) from exc
    finally:
        if proc_h is not None:
            if proc_h.returncode is None:
                _kill_process_tree(proc_h)
                with contextlib.suppress(Exception):
                    proc_h.wait(timeout=3)
            for stream_name in ("stdout", "stderr"):
                st = getattr(proc_h, stream_name, None)
                if st is not None:
                    with contextlib.suppress(Exception):
                        st.close()
        if tmp_path:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)

    elapsed = round(time.time() - started, 3)
    parsed = _extract_ndjson_result(proc.stdout)

    if parsed["errors"] or proc.returncode != 0 or not parsed["response"]:
        details = "; ".join(parsed["errors"]) if parsed["errors"] else (proc.stderr.strip() or proc.stdout.strip())
        raise RuntimeError(
            f"OpenCode query failed (model={resolved_model}, rc={proc.returncode}, elapsed={elapsed}s): "
            f"{details[:400] or 'empty response'}"
        )

    if __package__:
        from . import ledger as _ledger
    else:
        import ledger as _ledger

    tokens = dict(parsed["tokens"] or {})
    out_tok = int(tokens.get("output") or 0) + int(tokens.get("reasoning") or 0)
    spd = _ledger.compute_speed_metrics(
        output_tokens=out_tok,
        text=parsed["response"],
        latency_s=elapsed,
        ttft_ms=ttft_ms,
        gen_s=gen_s,
        stream_chunks=chunk_events,
    )

    return {
        "platform": "opencode",
        "model": resolved_model,
        "response": parsed["response"],
        "cost": parsed["cost"],
        "tokens": tokens,
        "finish_reason": parsed["finish_reason"],
        "elapsed_sec": elapsed,
        "ttft_ms": spd["ttft_ms"],
        "gen_s": spd["gen_s"],
        "tok_s": spd["tok_s"],
        "e2e_tok_s": spd["e2e_tok_s"],
        "tok_estimated": spd["tok_estimated"],
        "cwd": run_cwd,
    }


def _configure_utf8_stdio() -> None:
    """Ensure UTF-8 output on Windows consoles."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass


def main() -> int:
    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="OpenCode headless CLI bridge for AIHub")
    parser.add_argument("--status", action="store_true", help="Inspect OpenCode CLI availability")
    parser.add_argument("--offline", action="store_true", help="Use offline status/model checks only")
    parser.add_argument("--list-models", action="store_true", help="List available OpenCode models")
    parser.add_argument("--model", default=None, help="Model ID or alias (default: opencode/deepseek-v4.1-flash-free)")
    parser.add_argument("--prompt", default=None, help="Prompt text to send")
    parser.add_argument("--cwd", default=None, help="Optional working directory")
    parser.add_argument("--timeout", type=int, default=120, help="CLI timeout in seconds")
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    args = parser.parse_args()

    if args.status:
        print(json.dumps(check_status(offline=args.offline), ensure_ascii=False, indent=2))
        return 0

    if args.list_models:
        print(json.dumps(list_models(offline=args.offline), ensure_ascii=False, indent=2))
        return 0

    if args.prompt:
        result = query(args.prompt, model=args.model, cwd=args.cwd, timeout=args.timeout)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(result["response"])
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
