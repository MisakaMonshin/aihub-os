"""Thread-safe JSONL call ledger and health circuit breaker for AIHub."""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union


CST = timezone(timedelta(hours=8))
_REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STATE_DIR = Path(os.environ.get("AIHUB_STATE_DIR") or str(Path.home() / ".aihub" / "state"))
_LOCK = threading.Lock()
# Marker emitted when upstream SSE carries no credit usage.
CREDITS_NOT_REPORTED = "not_reported_by_sse"


@contextlib.contextmanager
def _state_file_lock(sdir: Path) -> Iterator[None]:
    """Cross-process advisory lock over `<state_dir>/.state.lock` paired with `_LOCK`."""
    lock_path = sdir / ".state.lock"
    with open(lock_path, "a+", encoding="utf-8") as lf:
        if os.name == "nt":
            import msvcrt

            lf.seek(0)
            msvcrt.locking(lf.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt

                with contextlib.suppress(OSError):
                    lf.seek(0)
                    msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                with contextlib.suppress(OSError):
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _resolve_state_dir(state_dir: Optional[Union[str, Path]] = None) -> Path:
    path = Path(state_dir) if state_dir is not None else DEFAULT_STATE_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def _now_cst(now: Optional[Union[datetime, float, int]] = None) -> datetime:
    if now is None:
        return datetime.now(CST)
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(float(now), tz=CST)
    if now.tzinfo is None:
        return now.replace(tzinfo=CST)
    return now.astimezone(CST)


def _route_key(platform: str, model: Optional[str]) -> str:
    return f"{str(platform).strip().lower()}:{str(model or 'default').strip().lower()}"


def _truncate_err(error: Optional[Any], limit: int = 300) -> Optional[str]:
    if error is None:
        return None
    text = str(error).strip().replace("\r", " ").replace("\n", " ")
    if not text:
        return None
    return text[:limit]


_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]")


def estimate_tokens(text: Optional[str]) -> int:
    """Roughly estimate token count for mixed CJK/ASCII text when usage is absent."""
    s = str(text or "").strip()
    if not s:
        return 0
    cjk_count = len(_CJK_RE.findall(s))
    other_count = len(s) - cjk_count
    return max(1, round(cjk_count * 1.15 + other_count / 3.8))


def compute_speed_metrics(
    *,
    output_tokens: int = 0,
    text: str = "",
    latency_s: float = 0.0,
    ttft_ms: Optional[float] = None,
    gen_s: Optional[float] = None,
    stream_chunks: int = 0,
) -> Dict[str, Any]:
    """Compute standardized TTFT, streaming generation tok/s, and end-to-end tok/s."""
    out_tok = _safe_int(output_tokens, 0)
    tok_estimated = False
    if out_tok <= 0 and text and text.strip():
        out_tok = estimate_tokens(text)
        tok_estimated = True

    lat = max(0.0, _safe_float(latency_s, 0.0))
    ttft_val: Optional[float] = None
    if ttft_ms is not None and not isinstance(ttft_ms, bool):
        try:
            t_v = float(ttft_ms)
            if t_v >= 0.0:
                ttft_val = round(t_v, 1)
        except (TypeError, ValueError):
            ttft_val = None

    gen_val: Optional[float] = None
    if gen_s is not None and not isinstance(gen_s, bool):
        try:
            g_v = float(gen_s)
            if g_v >= 0.0:
                gen_val = round(g_v, 3)
        except (TypeError, ValueError):
            gen_val = None

    # Guard against buffered whole-message flushes masquerading as ultra-fast streaming tails.
    buffered_burst = False
    if stream_chunks in (1, 2) and lat >= 0.8 and gen_val is not None and gen_val < 0.45:
        buffered_burst = True
    elif gen_val is not None and gen_val > 0.0 and gen_val < 0.6 and out_tok > 0 and (out_tok / gen_val) > 600.0:
        buffered_burst = True

    if buffered_burst:
        ttft_val = None
        gen_val = None

    tok_s: Optional[float] = None
    if ttft_val is not None and gen_val is not None and gen_val >= 0.05 and out_tok >= 2:
        tok_s = round(out_tok / gen_val, 1)

    e2e_tok_s: Optional[float] = None
    if lat >= 0.05 and out_tok > 0:
        e2e_tok_s = round(out_tok / lat, 1)

    return {
        "output_tokens": out_tok,
        "tok_estimated": tok_estimated,
        "ttft_ms": ttft_val,
        "gen_s": gen_val,
        "tok_s": tok_s,
        "e2e_tok_s": e2e_tok_s,
    }


def _load_health_unlocked(health_path: Path) -> Dict[str, Dict[str, Any]]:
    if not health_path.is_file():
        return {}
    try:
        data = json.loads(health_path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except ValueError as exc:
        backup = health_path.with_name(f"{health_path.stem}.corrupt.{os.getpid()}.{time.time_ns()}.json")
        print(f"[ledger] warning: corrupt health.json backed up to {backup.name}: {exc}", file=sys.stderr)
        with contextlib.suppress(OSError):
            os.replace(health_path, backup)
        return {}
    except OSError:
        return {}


def _save_health_unlocked(health_path: Path, data: Dict[str, Dict[str, Any]]) -> None:
    tmp_path = health_path.with_name(
        f"{health_path.stem}.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.tmp"
    )
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(data, ensure_ascii=False, indent=2))
            fh.flush()
            with contextlib.suppress(OSError):
                os.fsync(fh.fileno())
        for idx in range(5):
            try:
                os.replace(tmp_path, health_path)
                break
            except PermissionError:
                if idx == 4:
                    raise
                time.sleep(0.05 * (idx + 1))
    finally:
        if tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()


def record_call(
    *,
    caller: str = "cli",
    tier: Optional[str] = None,
    platform: str = "",
    model: Optional[str] = None,
    ok: bool = True,
    latency_s: float = 0.0,
    ttft_ms: Optional[float] = None,
    tok_s: Optional[float] = None,
    e2e_tok_s: Optional[float] = None,
    tok_estimated: bool = False,
    prompt_chars: int = 0,
    response_chars: int = 0,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cost_credits: float = 0.0,
    credits_source: Optional[str] = None,
    fallback_from: Optional[Sequence[str]] = None,
    tag: Optional[str] = None,
    error: Optional[Any] = None,
    now: Optional[Union[datetime, float, int]] = None,
    state_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Append a non-sensitive metadata record to ledger.jsonl."""
    dt = _now_cst(now)
    entry: Dict[str, Any] = {
        "ts": dt.isoformat(timespec="seconds"),
        "epoch": round(dt.timestamp(), 3),
        "caller": str(caller or "cli"),
        "tier": tier,
        "platform": str(platform),
        "model": str(model or "default"),
        "ok": bool(ok),
        "latency_s": round(float(latency_s or 0.0), 3),
        "prompt_chars": int(prompt_chars or 0),
        "response_chars": int(response_chars or 0),
        "input_tokens": int(input_tokens or 0),
        "output_tokens": int(output_tokens or 0),
        "cost_credits": round(float(cost_credits or 0.0), 4),
        "fallback_from": list(fallback_from or []),
        "tag": tag,
        "error": _truncate_err(error),
    }
    credits_src = str(credits_source or "").strip()
    if credits_src:
        entry["credits_source"] = credits_src
    if ttft_ms is not None and not isinstance(ttft_ms, bool):
        entry["ttft_ms"] = round(float(ttft_ms), 1)
    if tok_s is not None and not isinstance(tok_s, bool):
        entry["tok_s"] = round(float(tok_s), 1)
    if e2e_tok_s is not None and not isinstance(e2e_tok_s, bool):
        entry["e2e_tok_s"] = round(float(e2e_tok_s), 1)
    if tok_estimated:
        entry["tok_estimated"] = True

    with _LOCK:
        sdir = _resolve_state_dir(state_dir)
        with _state_file_lock(sdir):
            ledger_path = sdir / "ledger.jsonl"
            line = json.dumps(entry, ensure_ascii=False) + "\n"
            with open(ledger_path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)

    return entry


def record_failure(
    platform: str,
    model: Optional[str],
    error: Any,
    cooldown_s: int = 300,
    now: Optional[Union[datetime, float, int]] = None,
    state_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Record a route failure and open/extend its circuit breaker cooldown with exponential backoff."""
    dt = _now_cst(now)
    epoch = dt.timestamp()
    base_cd = max(1, int(cooldown_s))
    key = _route_key(platform, model)

    with _LOCK:
        sdir = _resolve_state_dir(state_dir)
        with _state_file_lock(sdir):
            health_path = sdir / "health.json"
            data = _load_health_unlocked(health_path)
            prev = data.get(key) if isinstance(data.get(key), dict) else {}
            consecutive = _safe_int(prev.get("consecutive_failures"), 0) + 1
            eff_cd = min(3600, base_cd * (2 ** min(consecutive - 1, 5)))
            until_epoch = epoch + eff_cd
            until_dt = _now_cst(until_epoch)
            entry = {
                "platform": str(platform),
                "model": str(model or "default"),
                "consecutive_failures": consecutive,
                "effective_cooldown_s": eff_cd,
                "last_error": _truncate_err(error),
                "last_failure_epoch": round(epoch, 3),
                "last_failure_ts": dt.isoformat(timespec="seconds"),
                "cooldown_until_epoch": round(until_epoch, 3),
                "cooldown_until_ts": until_dt.isoformat(timespec="seconds"),
                "last_success_epoch": prev.get("last_success_epoch"),
                "last_success_ts": prev.get("last_success_ts"),
            }
            data[key] = entry
            _save_health_unlocked(health_path, data)
    return dict(entry)


def record_success(
    platform: str,
    model: Optional[str],
    now: Optional[Union[datetime, float, int]] = None,
    state_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Clear circuit breaker cooldown and mark route healthy while retaining failure history."""
    dt = _now_cst(now)
    epoch = dt.timestamp()
    key = _route_key(platform, model)

    with _LOCK:
        sdir = _resolve_state_dir(state_dir)
        with _state_file_lock(sdir):
            health_path = sdir / "health.json"
            data = _load_health_unlocked(health_path)
            prev = data.get(key) if isinstance(data.get(key), dict) else {}
            entry = {
                "platform": str(platform),
                "model": str(model or "default"),
                "consecutive_failures": 0,
                "last_error": prev.get("last_error"),
                "last_failure_epoch": prev.get("last_failure_epoch"),
                "last_failure_ts": prev.get("last_failure_ts"),
                "cooldown_until_epoch": 0.0,
                "cooldown_until_ts": None,
                "last_success_epoch": round(epoch, 3),
                "last_success_ts": dt.isoformat(timespec="seconds"),
            }
            data[key] = entry
            _save_health_unlocked(health_path, data)
    return dict(entry)


def is_in_cooldown(
    platform: str,
    model: Optional[str],
    now: Optional[Union[datetime, float, int]] = None,
    state_dir: Optional[Union[str, Path]] = None,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Return `(True, entry)` if `(platform, model)` is inside active cooldown."""
    dt = _now_cst(now)
    epoch = dt.timestamp()
    key = _route_key(platform, model)

    with _LOCK:
        sdir = _resolve_state_dir(state_dir)
        with _state_file_lock(sdir):
            data = _load_health_unlocked(sdir / "health.json")
            raw_entry = data.get(key)
            entry = dict(raw_entry) if isinstance(raw_entry, dict) else None
    if entry is None:
        return False, None

    until_epoch = _safe_float(entry.get("cooldown_until_epoch"), 0.0)
    if until_epoch > epoch:
        entry["cooldown_remaining_s"] = round(until_epoch - epoch, 1)
        return True, entry
    return False, entry


def get_health(
    now: Optional[Union[datetime, float, int]] = None,
    state_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Return current health & active cooldown annotations for all tracked routes."""
    epoch = _now_cst(now).timestamp()
    with _LOCK:
        sdir = _resolve_state_dir(state_dir)
        with _state_file_lock(sdir):
            data = _load_health_unlocked(sdir / "health.json")

    result: Dict[str, Dict[str, Any]] = {}
    for key, val in data.items():
        if not isinstance(val, dict):
            continue
        item = dict(val)
        until_epoch = _safe_float(item.get("cooldown_until_epoch"), 0.0)
        rem = max(0.0, until_epoch - epoch)
        in_cd = rem > 0.0
        item["in_cooldown"] = in_cd
        item["cooldown_remaining_s"] = round(rem, 1)
        item["state"] = (
            "open"
            if in_cd
            else ("half_open" if _safe_int(item.get("consecutive_failures"), 0) > 0 else "closed")
        )
        result[key] = item
    return result


def reset_health(state_dir: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    """Clear all circuit breaker state."""
    with _LOCK:
        sdir = _resolve_state_dir(state_dir)
        with _state_file_lock(sdir):
            health_path = sdir / "health.json"
            _save_health_unlocked(health_path, {})
    return {"ok": True, "cleared": True, "health_file": str(health_path)}


def _is_free_entry(entry: Dict[str, Any]) -> bool:
    cost = _safe_float(entry.get("cost_credits"), 0.0)
    model = str(entry.get("model") or "").lower()
    tier = str(entry.get("tier") or "").lower()
    platform = str(entry.get("platform") or "").lower()
    if cost > 0.0:
        return False
    return tier == "free" or platform == "opencode" or "-free" in model


def _median(vals: Sequence[float]) -> Optional[float]:
    if not vals:
        return None
    s = sorted(vals)
    mid = len(s) // 2
    if len(s) % 2 == 1:
        return float(s[mid])
    return (s[mid - 1] + s[mid]) / 2.0


def _opt_pos_float(val: Any, allow_zero: bool = False) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        v = float(val)
    except (TypeError, ValueError):
        return None
    if v < 0.0 or (not allow_zero and v <= 0.0):
        return None
    return v


def summarize(
    days: int = 7,
    now: Optional[Union[datetime, float, int]] = None,
    state_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Aggregate call statistics from ledger.jsonl over the trailing `days` window."""
    days = max(1, int(days or 7))
    epoch_now = _now_cst(now).timestamp()
    cutoff = epoch_now - days * 86400.0

    with _LOCK:
        sdir = _resolve_state_dir(state_dir)
        with _state_file_lock(sdir):
            ledger_path = sdir / "ledger.jsonl"
            lines = ledger_path.read_text(encoding="utf-8", errors="replace").splitlines() if ledger_path.is_file() else []

    rows: List[Dict[str, Any]] = []
    for raw in lines:
        raw = raw.strip()
        if not raw or not raw.startswith("{"):
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and _safe_float(obj.get("epoch"), 0.0) >= cutoff:
            rows.append(obj)

    total_calls = len(rows)
    succeeded = sum(1 for r in rows if r.get("ok"))
    failed = total_calls - succeeded
    free_calls = sum(1 for r in rows if _is_free_entry(r))
    fallback_calls = sum(1 for r in rows if r.get("fallback_from"))
    latencies = [
        _safe_float(r.get("latency_s"), -1.0)
        for r in rows
        if r.get("latency_s") is not None
    ]
    latencies = [v for v in latencies if v >= 0.0]
    avg_latency_s = round(sum(latencies) / len(latencies), 3) if latencies else 0.0

    all_ttfts: List[float] = []
    all_tok_s: List[float] = []
    all_e2e_tok_s: List[float] = []
    by_platform: Dict[str, Dict[str, Any]] = {}
    by_tier: Dict[str, Dict[str, Any]] = {}
    tag_acc: Dict[str, Dict[str, Any]] = {}
    route_acc: Dict[str, Dict[str, Any]] = {}

    for r in rows:
        plat = str(r.get("platform") or "unknown")
        mdl = str(r.get("model") or "default")
        is_ok = bool(r.get("ok"))
        cr = _safe_float(r.get("cost_credits"), 0.0)

        pstat = by_platform.setdefault(
            plat, {"total": 0, "ok": 0, "failed": 0, "credits": 0.0, "unreported_calls": 0}
        )
        pstat["total"] += 1
        pstat["ok" if is_ok else "failed"] += 1
        pstat["credits"] = round(pstat["credits"] + cr, 4)
        if is_ok and r.get("credits_source") == CREDITS_NOT_REPORTED:
            pstat["unreported_calls"] += 1

        tier = str(r.get("tier") or "direct")
        tstat = by_tier.setdefault(tier, {"total": 0, "ok": 0, "failed": 0})
        tstat["total"] += 1
        tstat["ok" if is_ok else "failed"] += 1

        tag_label = str(r.get("tag") or r.get("caller") or "untagged").strip() or "untagged"
        tgstat = tag_acc.setdefault(
            tag_label,
            {"tag": tag_label, "calls": 0, "ok": 0, "failed": 0, "credits": 0.0, "lat_sum": 0.0, "platforms": set()},
        )
        tgstat["calls"] += 1
        tgstat["ok" if is_ok else "failed"] += 1
        tgstat["credits"] = round(tgstat["credits"] + cr, 4)
        lat_tag = _opt_pos_float(r.get("latency_s"), allow_zero=True)
        if lat_tag is not None:
            tgstat["lat_sum"] += lat_tag
        tgstat["platforms"].add(plat)

        rkey = _route_key(plat, mdl)
        rstat = route_acc.setdefault(
            rkey,
            {
                "platform": plat,
                "model": mdl,
                "calls": 0,
                "ok": 0,
                "failed": 0,
                "latencies": [],
                "ttfts": [],
                "tok_s": [],
                "e2e_tok_s": [],
                "last_ttft_ms": None,
                "last_tok_s": None,
                "last_e2e_tok_s": None,
                "tok_estimated": False,
            },
        )
        rstat["calls"] += 1
        rstat["ok" if is_ok else "failed"] += 1
        if is_ok:
            lat_v = _opt_pos_float(r.get("latency_s"), allow_zero=True)
            if lat_v is not None:
                rstat["latencies"].append(lat_v)
            ttft_v = _opt_pos_float(r.get("ttft_ms"), allow_zero=True)
            if ttft_v is not None:
                all_ttfts.append(ttft_v)
                rstat["ttfts"].append(ttft_v)
                rstat["last_ttft_ms"] = round(ttft_v, 1)
            tps_v = _opt_pos_float(r.get("tok_s"))
            if tps_v is not None:
                all_tok_s.append(tps_v)
                rstat["tok_s"].append(tps_v)
                rstat["last_tok_s"] = round(tps_v, 1)
            e2e_v = _opt_pos_float(r.get("e2e_tok_s"))
            if e2e_v is not None:
                all_e2e_tok_s.append(e2e_v)
                rstat["e2e_tok_s"].append(e2e_v)
                rstat["last_e2e_tok_s"] = round(e2e_v, 1)
            if r.get("tok_estimated"):
                rstat["tok_estimated"] = True

    by_route: Dict[str, Dict[str, Any]] = {}
    for rkey, acc in route_acc.items():
        lats = acc["latencies"]
        ttfts = acc["ttfts"]
        tpss = acc["tok_s"]
        e2es = acc["e2e_tok_s"]
        p50_t = _median(ttfts)
        by_route[rkey] = {
            "platform": acc["platform"],
            "model": acc["model"],
            "calls": acc["calls"],
            "ok": acc["ok"],
            "failed": acc["failed"],
            "avg_latency_s": round(sum(lats) / len(lats), 3) if lats else None,
            "avg_ttft_ms": round(sum(ttfts) / len(ttfts), 1) if ttfts else None,
            "p50_ttft_ms": round(p50_t, 1) if p50_t is not None else None,
            "avg_tok_s": round(sum(tpss) / len(tpss), 1) if tpss else None,
            "avg_e2e_tok_s": round(sum(e2es) / len(e2es), 1) if e2es else None,
            "last_ttft_ms": acc["last_ttft_ms"],
            "last_tok_s": acc["last_tok_s"],
            "last_e2e_tok_s": acc["last_e2e_tok_s"],
            "tok_estimated": acc["tok_estimated"],
            "ttft_samples": len(ttfts),
            "speed_samples": len(tpss),
        }

    by_tag: List[Dict[str, Any]] = []
    for tg in sorted(tag_acc.values(), key=lambda x: (-x["calls"], -x["credits"], x["tag"]))[:12]:
        calls_cnt = tg["calls"] or 1
        by_tag.append(
            {
                "tag": tg["tag"],
                "calls": tg["calls"],
                "ok": tg["ok"],
                "failed": tg["failed"],
                "credits": tg["credits"],
                "avg_latency_s": round(tg["lat_sum"] / calls_cnt, 3),
                "platforms": sorted(tg["platforms"]),
            }
        )

    total_credits = round(sum(float(v.get("credits") or 0.0) for v in by_platform.values()), 4)
    p50_all_ttft = _median(all_ttfts)
    return {
        "days": days,
        "total_calls": total_calls,
        "succeeded": succeeded,
        "failed": failed,
        "success_rate": round(succeeded / total_calls, 4) if total_calls else 0.0,
        "free_calls": free_calls,
        "free_ratio": round(free_calls / total_calls, 4) if total_calls else 0.0,
        "fallback_calls": fallback_calls,
        "total_credits": total_credits,
        "avg_latency_s": avg_latency_s,
        "avg_ttft_ms": round(sum(all_ttfts) / len(all_ttfts), 1) if all_ttfts else None,
        "p50_ttft_ms": round(p50_all_ttft, 1) if p50_all_ttft is not None else None,
        "avg_tok_s": round(sum(all_tok_s) / len(all_tok_s), 1) if all_tok_s else None,
        "avg_e2e_tok_s": round(sum(all_e2e_tok_s) / len(all_e2e_tok_s), 1) if all_e2e_tok_s else None,
        "by_platform": by_platform,
        "by_tier": by_tier,
        "by_tag": by_tag,
        "by_route": by_route,
        "recent": rows[-10:],
    }
