"""Semantic tier router with expiry awareness, health cooldowns, and auto-fallback."""

from __future__ import annotations

import math
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

if __package__:
    from . import agent_hub, ledger, upstream_guard
else:
    import agent_hub
    import ledger
    import upstream_guard


CST = timezone(timedelta(hours=8))

TIER_ALIASES: Dict[str, str] = {
    "0x": "free",
    "zero": "free",
    "fast": "flash",
    "cheap": "flash",
    "main": "pro",
    "standard": "pro",
    "hard": "flagship",
    "best": "flagship",
    "deep": "flagship",
}

TIER_CHAINS: Dict[str, List[Tuple[str, str, Dict[str, Any]]]] = {
    "free": [
        ("opencode", "opencode/deepseek-v4.1-flash-free", {}),
        ("opencode", "opencode/hy4-flash-free", {}),
        ("ollama", "llama3.2", {}),
    ],
    "flash": [
        ("opencode", "opencode/deepseek-v4.1-flash-free", {}),
        ("xai", "grok-3-mini", {}),
        ("openai", "gpt-4.1-nano", {}),
        ("stepfun", "step-3.7-flash", {}),
        ("ollama", "llama3.2", {}),
    ],
    "pro": [
        ("xai", "grok-3-mini", {}),
        ("deepseek", "deepseek-chat", {}),
        ("openai", "gpt-4.1-mini", {}),
        ("stepfun", "step-5", {}),
        ("openrouter", "openrouter/auto", {}),
    ],
    "flagship": [
        ("xai", "grok-3", {}),
        ("openai", "gpt-4.1", {}),
        ("deepseek", "deepseek-reasoner", {}),
        ("stepfun", "step-5", {}),
        ("openrouter", "openrouter/auto", {}),
    ],
}

_USAGE_PLATFORMS = ("opencode", "stepfun", "xai", "openai", "deepseek", "openrouter", "ollama", "custom")


def _parse_now(now: Optional[Union[datetime, float, int]]) -> datetime:
    if now is None:
        return datetime.now(CST)
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(float(now), tz=CST)
    if now.tzinfo is None:
        return now.replace(tzinfo=CST)
    return now.astimezone(CST)


def normalize_tier(tier: Optional[str]) -> str:
    """Resolve semantic tier name or alias into canonical tier."""
    key = str(tier or "free").strip().lower()
    canonical = TIER_ALIASES.get(key, key)
    if canonical not in TIER_CHAINS:
        valid = sorted(list(TIER_CHAINS.keys()) + list(TIER_ALIASES.keys()))
        raise ValueError(f"Unknown tier '{tier}'. Choose from {valid}")
    return canonical


def _safe_num(val: Any, cast: Any, default: Any = 0) -> Any:
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, str):
        val = val.strip().replace(",", "")
        if not val:
            return default
    try:
        return cast(val)
    except (TypeError, ValueError):
        return default


def _first_present(mapping: Dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if k in mapping and mapping[k] is not None:
            return mapping[k]
    return None


def _parse_iso_cst(raw: Any, field: str) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    except ValueError:
        print(f"[router] warning: malformed {field} value {raw!r}; ignoring gate", file=sys.stderr)
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CST)
    return dt.astimezone(CST)


def _is_expired(meta: Dict[str, Any], dt_now: datetime) -> bool:
    exp = meta.get("expires_at")
    if not exp:
        return False
    try:
        exp_dt = datetime.fromisoformat(str(exp).strip().replace("Z", "+00:00"))
    except ValueError:
        print(f"[router] warning: malformed expires_at value {exp!r}; treating as non-expired", file=sys.stderr)
        return False
    if exp_dt.tzinfo is None:
        exp_dt = exp_dt.replace(tzinfo=CST)
    return dt_now >= exp_dt.astimezone(CST)


def _is_inactive(meta: Dict[str, Any], dt_now: datetime) -> bool:
    if _is_expired(meta, dt_now):
        return True
    start_dt = _parse_iso_cst(meta.get("active_from"), "active_from")
    return bool(start_dt is not None and dt_now < start_dt)


def is_promo_expired(platform: str, model: str, now: Optional[Union[datetime, float, int]] = None) -> bool:
    """True only when every TIER_CHAINS entry for `(platform, model)` is an expired promo-only route."""
    dt_now = _parse_now(now)
    seen = False
    for chain in TIER_CHAINS.values():
        for plat, mod, meta in chain:
            if plat == platform and mod == model:
                if meta.get("permanent_model"):
                    return False
                seen = True
                if not _is_expired(meta, dt_now):
                    return False
    return seen


def resolve_candidates(
    tier: str,
    now: Optional[Union[datetime, float, int]] = None,
    state_dir: Optional[Union[str, Path]] = None,
) -> List[Dict[str, Any]]:
    """Return active non-expired tier candidates with cooled routes demoted to the tail."""
    canonical = normalize_tier(tier)
    dt_now = _parse_now(now)
    health_snapshot = ledger.get_health(now=dt_now, state_dir=state_dir)
    healthy: List[Dict[str, Any]] = []
    cooled: List[Dict[str, Any]] = []
    seen: set[Tuple[str, str]] = set()

    for platform, model, meta in TIER_CHAINS[canonical]:
        if _is_inactive(meta, dt_now):
            continue
        route_pair = (platform, model)
        if route_pair in seen:
            continue
        seen.add(route_pair)
        cd_entry = health_snapshot.get(ledger._route_key(platform, model))
        in_cd = bool(cd_entry and cd_entry.get("in_cooldown"))
        cd_info = dict(cd_entry) if cd_entry is not None else None
        item = {
            "platform": platform,
            "model": model,
            "meta": dict(meta),
            "cooled": in_cd,
            "cooldown_info": cd_info,
        }
        (cooled if in_cd else healthy).append(item)

    return healthy + cooled


def _extract_dispatch_payload(out: Any, platform: str, model: str, *, latency_s: float = 0.0) -> Dict[str, Any]:
    """Normalize dict or str responses returned by AgentHub.dispatch."""
    if isinstance(out, dict):
        text = str(out.get("result") or out.get("response") or out.get("text") or "")
        usage = out.get("usage") if isinstance(out.get("usage"), dict) else {}
        actual_model = str(out.get("model") or model)
        in_tok = _safe_num(_first_present(usage, "input_tokens", "inputTokens", "input", "prompt_tokens"), int, 0)
        out_tok = _safe_num(_first_present(usage, "output_tokens", "outputTokens", "output", "completion_tokens"), int, 0)
        reason_tok = _safe_num(_first_present(usage, "reasoning_tokens", "reasoning"), int, 0)
        cost_credits = _safe_num(_first_present(out, "total_credits", "credit"), float, 0.0)
        credits_source = out.get("credits_source")
        ttft_ms = _first_present(out, "ttft_ms")
        gen_s = _first_present(out, "gen_s")
        raw_tok_s = _first_present(out, "tok_s")
        raw_e2e_tok_s = _first_present(out, "e2e_tok_s")
        raw_est = bool(out.get("tok_estimated", False))
        eff_lat = _safe_num(_first_present(out, "latency_s", "elapsed_sec"), float, latency_s) or latency_s
    else:
        text = str(out or "")
        usage = {}
        actual_model = str(model)
        in_tok = out_tok = reason_tok = 0
        cost_credits = 0.0
        credits_source = ttft_ms = gen_s = raw_tok_s = raw_e2e_tok_s = None
        raw_est = False
        eff_lat = latency_s

    if not text.strip():
        raise RuntimeError(f"{platform}:{actual_model} returned an empty response")

    spd = ledger.compute_speed_metrics(
        output_tokens=out_tok + reason_tok,
        text=text,
        latency_s=eff_lat,
        ttft_ms=ttft_ms,
        gen_s=gen_s,
    )
    return {
        "response": text,
        "actual_model": actual_model,
        "usage": usage,
        "input_tokens": in_tok,
        "output_tokens": spd["output_tokens"] if (out_tok + reason_tok) <= 0 else (out_tok + reason_tok),
        "cost_credits": cost_credits,
        "credits_source": credits_source,
        "ttft_ms": spd["ttft_ms"],
        "gen_s": spd["gen_s"],
        "tok_s": _safe_num(raw_tok_s, float, spd["tok_s"]),
        "e2e_tok_s": _safe_num(raw_e2e_tok_s, float, spd["e2e_tok_s"]),
        "tok_estimated": raw_est or spd["tok_estimated"],
    }


def _cooldown_seconds_for_error(exc: Exception) -> int:
    msg = str(exc).lower()
    if "model is unknown" in msg or "unsupported" in msg or "retired/unavailable" in msg:
        return 3600
    if "free-limit" in msg or "free usage limit" in msg or "quota exceeded" in msg:
        return 1800
    if "timed out" in msg or "timeout" in msg:
        return 600
    if "requires environment variable" in msg or "authentication required" in msg or "unauthorized" in msg:
        return 180
    if "429" in msg or "rate limit" in msg or "too many requests" in msg or "overloaded" in msg:
        return 120
    return 300


_GUARDS = {
    key: upstream_guard.UpstreamRiskGuard(policy)
    for key, policy in upstream_guard.CHANNEL_RISK_POLICIES.items()
}
_TERMINAL_ERRORS = (upstream_guard.PrivacyPreflightError, upstream_guard.SyntheticProbeBlockedError)


def _prepare_prompt(prompt, role, context_files, output_format, inline_only):
    upstream_guard.assert_privacy_clean(prompt)
    if context_files:
        # Freeze the selected slices so fallback attempts never reopen unchecked files.
        prompt = agent_hub.build_worker_prompt(
            task=prompt, role=role, context_files=context_files,
            output_format=output_format, inline_only=inline_only,
        )
        upstream_guard.assert_privacy_clean(prompt)
        return dict(prompt=prompt, role=None, context_files=None, output_format=None, inline_only=False)
    for text in (role, output_format):
        if text:
            upstream_guard.assert_privacy_clean(text)
    return dict(prompt=prompt, role=role, context_files=context_files,
                output_format=output_format, inline_only=inline_only)


def _guarded_dispatch(hub: Any, *, platform: str, is_probe: bool, **kwargs: Any) -> Any:
    guard = _GUARDS.get(platform, _GUARDS["custom"])
    with guard.slot(is_probe=is_probe) as lease:
        lease.assert_still_valid()
        try:
            result = hub.dispatch(platform=platform, **kwargs)
        except Exception as exc:
            status = (getattr(exc, "status_code", None) or getattr(exc, "code", None)
                      or getattr(exc.__cause__, "code", None))
            if not isinstance(status, int):
                match = re.search(r"\b(401|403|429)\b", str(status or exc))
                status = int(match[1]) if match else 500
            if status in (401, 403):
                lease.observe_auth_failure(status)
            elif status == 429:
                lease.observe_rate_limit()
            else:
                lease.observe_error(status)
            raise
        lease.observe_success()
        return result


def route_query(
    prompt: str,
    tier: str = "free",
    *,
    role: Optional[str] = None,
    context_files: Optional[Sequence[Any]] = None,
    output_format: Optional[str] = None,
    timeout: int = 120,
    inline_only: bool = True,
    caller: str = "cli",
    tag: Optional[str] = None,
    hub: Any = None,
    is_probe: bool = False,
    now: Optional[Union[datetime, float, int]] = None,
    state_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Dispatch `prompt` along `tier` fallback chain with health circuit breaking and ledger."""
    prepared = _prepare_prompt(prompt, role, context_files, output_format, inline_only)
    canonical = normalize_tier(tier)
    candidates = resolve_candidates(canonical, now=now, state_dir=state_dir)
    if not candidates:
        raise RuntimeError(f"No non-expired candidate routes available for tier '{canonical}'.")

    if hub is None:
        hub = agent_hub.AgentHub()

    fallback_from: List[str] = []
    attempts: List[Dict[str, Any]] = []
    deadline = time.monotonic() + max(1.0, float(timeout or 120))

    for cand in candidates:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        platform = cand["platform"]
        model = cand["model"]
        if cand["meta"].get("expires_at") and _is_expired(cand["meta"], _parse_now(now)):
            continue
        t0 = time.time()
        cand_timeout = min(int(timeout or 120), max(1, int(math.ceil(remaining))))
        try:
            use_usage = platform in _USAGE_PLATFORMS
            out = _guarded_dispatch(
                hub, is_probe=is_probe, **prepared,
                platform=platform,
                model=model,
                allow_paid=True,
                timeout=cand_timeout,
                return_usage=use_usage,
                disable_tools=inline_only,
                enable_subagents=not inline_only,
            )
            latency_s = round(time.time() - t0, 3)
            parsed = _extract_dispatch_payload(out, platform, model, latency_s=latency_s)

            try:
                ledger.record_success(platform, model, now=now, state_dir=state_dir)
                ledger.record_call(
                    caller=caller,
                    tier=canonical,
                    platform=platform,
                    model=parsed["actual_model"],
                    ok=True,
                    latency_s=latency_s,
                    ttft_ms=parsed["ttft_ms"],
                    tok_s=parsed["tok_s"],
                    e2e_tok_s=parsed["e2e_tok_s"],
                    tok_estimated=parsed["tok_estimated"],
                    prompt_chars=len(prompt or ""),
                    response_chars=len(parsed["response"]),
                    input_tokens=parsed["input_tokens"],
                    output_tokens=parsed["output_tokens"],
                    cost_credits=parsed["cost_credits"],
                    credits_source=parsed["credits_source"],
                    fallback_from=fallback_from,
                    tag=tag,
                    now=now,
                    state_dir=state_dir,
                )
            except OSError:
                pass

            attempts.append(
                {
                    "platform": platform,
                    "model": parsed["actual_model"],
                    "ok": True,
                    "latency_s": latency_s,
                    "ttft_ms": parsed["ttft_ms"],
                    "tok_s": parsed["tok_s"],
                    "e2e_tok_s": parsed["e2e_tok_s"],
                }
            )
            return {
                "ok": True,
                "tier": canonical,
                "platform": platform,
                "model": parsed["actual_model"],
                "requested_model": model,
                "response": parsed["response"],
                "latency_s": latency_s,
                "ttft_ms": parsed["ttft_ms"],
                "gen_s": parsed["gen_s"],
                "tok_s": parsed["tok_s"],
                "e2e_tok_s": parsed["e2e_tok_s"],
                "output_tokens": parsed["output_tokens"],
                "tok_estimated": parsed["tok_estimated"],
                "usage": parsed["usage"],
                "cost_credits": parsed["cost_credits"],
                "fallback_from": fallback_from,
                "attempts": attempts,
            }
        except _TERMINAL_ERRORS:
            raise
        except Exception as exc:
            latency_s = round(time.time() - t0, 3)
            fallback_from.append(f"{platform}:{model}")
            attempts.append(
                {
                    "platform": platform,
                    "model": model,
                    "ok": False,
                    "latency_s": latency_s,
                    "error": str(exc)[:300],
                }
            )
            if isinstance(exc, upstream_guard.GuardBlockedError):
                continue
            try:
                ledger.record_failure(
                    platform,
                    model,
                    exc,
                    cooldown_s=_cooldown_seconds_for_error(exc),
                    now=now,
                    state_dir=state_dir,
                )
            except OSError:
                pass

    last_err = "; ".join(f"{a['platform']}:{a['model']} -> {a.get('error', '')}" for a in attempts)
    try:
        ledger.record_call(
            caller=caller,
            tier=canonical,
            platform=attempts[-1]["platform"] if attempts else canonical,
            model=attempts[-1]["model"] if attempts else "none",
            ok=False,
            latency_s=round(sum(float(a.get("latency_s") or 0.0) for a in attempts), 3),
            prompt_chars=len(prompt or ""),
            response_chars=0,
            fallback_from=fallback_from[:-1],
            tag=tag,
            error=last_err,
            now=now,
            state_dir=state_dir,
        )
    except OSError:
        pass
    raise RuntimeError(f"All routes failed for tier '{canonical}': {last_err}")


def direct_query(
    platform: str,
    model: Optional[str],
    prompt: str,
    *,
    role: Optional[str] = None,
    context_files: Optional[Sequence[Any]] = None,
    output_format: Optional[str] = None,
    timeout: int = 120,
    inline_only: bool = True,
    caller: str = "cli",
    tag: Optional[str] = None,
    hub: Any = None,
    is_probe: bool = False,
    now: Optional[Union[datetime, float, int]] = None,
    state_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Dispatch to a single explicitly chosen `(platform, model)` with ledger/health tracking."""
    prepared = _prepare_prompt(prompt, role, context_files, output_format, inline_only)
    if hub is None:
        hub = agent_hub.AgentHub()

    norm_plat = hub._normalize_platform(platform)
    eff_model = model or hub._recommended_model(norm_plat) or "default"
    if not model and is_promo_expired(norm_plat, eff_model, now):
        raise RuntimeError(
            f"Default model '{norm_plat}:{eff_model}' is an expired promo; pass an explicit non-expired model."
        )
    t0 = time.time()
    try:
        use_usage = norm_plat in _USAGE_PLATFORMS
        out = _guarded_dispatch(
            hub, is_probe=is_probe, **prepared,
            platform=norm_plat,
            model=eff_model,
            allow_paid=True,
            timeout=timeout,
            return_usage=use_usage,
            disable_tools=inline_only,
            enable_subagents=not inline_only,
        )
        latency_s = round(time.time() - t0, 3)
        parsed = _extract_dispatch_payload(out, norm_plat, eff_model, latency_s=latency_s)

        try:
            ledger.record_success(norm_plat, eff_model, now=now, state_dir=state_dir)
            ledger.record_call(
                caller=caller,
                tier="direct",
                platform=norm_plat,
                model=parsed["actual_model"],
                ok=True,
                latency_s=latency_s,
                ttft_ms=parsed["ttft_ms"],
                tok_s=parsed["tok_s"],
                e2e_tok_s=parsed["e2e_tok_s"],
                tok_estimated=parsed["tok_estimated"],
                prompt_chars=len(prompt or ""),
                response_chars=len(parsed["response"]),
                input_tokens=parsed["input_tokens"],
                output_tokens=parsed["output_tokens"],
                cost_credits=parsed["cost_credits"],
                credits_source=parsed["credits_source"],
                tag=tag,
                now=now,
                state_dir=state_dir,
            )
        except OSError:
            pass
        return {
            "ok": True,
            "tier": "direct",
            "platform": norm_plat,
            "model": parsed["actual_model"],
            "requested_model": eff_model,
            "response": parsed["response"],
            "latency_s": latency_s,
            "ttft_ms": parsed["ttft_ms"],
            "gen_s": parsed["gen_s"],
            "tok_s": parsed["tok_s"],
            "e2e_tok_s": parsed["e2e_tok_s"],
            "output_tokens": parsed["output_tokens"],
            "tok_estimated": parsed["tok_estimated"],
            "usage": parsed["usage"],
            "cost_credits": parsed["cost_credits"],
            "fallback_from": [],
            "attempts": [
                {
                    "platform": norm_plat,
                    "model": parsed["actual_model"],
                    "ok": True,
                    "latency_s": latency_s,
                    "ttft_ms": parsed["ttft_ms"],
                    "tok_s": parsed["tok_s"],
                    "e2e_tok_s": parsed["e2e_tok_s"],
                }
            ],
        }
    except (*_TERMINAL_ERRORS, upstream_guard.GuardBlockedError):
        raise
    except Exception as exc:
        latency_s = round(time.time() - t0, 3)
        try:
            ledger.record_failure(
                norm_plat,
                eff_model,
                exc,
                cooldown_s=_cooldown_seconds_for_error(exc),
                now=now,
                state_dir=state_dir,
            )
            ledger.record_call(
                caller=caller,
                tier="direct",
                platform=norm_plat,
                model=eff_model,
                ok=False,
                latency_s=latency_s,
                prompt_chars=len(prompt or ""),
                response_chars=0,
                tag=tag,
                error=str(exc),
                now=now,
                state_dir=state_dir,
            )
        except OSError:
            pass
        raise


def expiry_alerts(now: Optional[Union[datetime, float, int]] = None) -> List[Dict[str, Any]]:
    """Return any configured time-windowed promo routes and their expiration status."""
    dt_now = _parse_now(now)
    alerts: List[Dict[str, Any]] = []
    seen = set()
    for tier_name, chain in TIER_CHAINS.items():
        for plat, mod, meta in chain:
            exp = meta.get("expires_at")
            if not exp:
                continue
            route_id = f"{plat}:{mod}"
            if route_id in seen:
                continue
            seen.add(route_id)
            dl = datetime.fromisoformat(str(exp).replace("Z", "+00:00")).astimezone(CST)
            delta_s = (dl - dt_now).total_seconds()
            expired = delta_s <= 0
            alerts.append(
                {
                    "id": route_id,
                    "tier": tier_name,
                    "deadline": dl.isoformat(),
                    "expired": expired,
                    "days_left": 0 if expired else int(math.ceil(delta_s / 86400.0)),
                }
            )
    return alerts
