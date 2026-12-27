#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shared upstream risk-control policy, generation-bound guard, and privacy redactor.

Zero-dependency Python 3.12 standard-library module providing:
- Per-channel risk policies (concurrency caps, sliding per-minute rate limits, probe bans);
- Generation-fenced circuit breaker with single-owner half-open recovery and clock-failure safety;
- Best-effort sensitive text/object redaction and outbound prompt privacy preflight.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
import math
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple


VALID_TRANSPORT_MODES: Tuple[str, ...] = (
    "official_api",
    "official_cli",
    "native_kernel",
    "mcp_seat_only",
    "desktop_bridge",
)

VALID_AUTHORIZATION_STATES: Tuple[str, ...] = (
    "approved",
    "unknown",
    "denied",
)

_SENSITIVE_KEY_NAMES = frozenset({
    "token",
    "access_token",
    "refresh_token",
    "operationtoken",
    "opertoken",
    "encryptedtoken",
    "x-token",
    "apikey",
    "api_key",
    "authorization",
    "cookie",
    "set-cookie",
    "deviceid",
    "device_id",
    "installid",
    "install_id",
    "sessionkey",
    "session_key",
    "secret",
    "password",
})

_COOKIE_HEADER_RE = re.compile(
    r"((?:Set-Cookie|Cookie)\s*[:=]\s*)([^\r\n|]+)",
    re.IGNORECASE,
)
_COOKIE_PAIR_VAL_RE = re.compile(r"([A-Za-z0-9_.-]+=)([^;\r\n|]+)")

_SENSITIVE_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    # Private key PEM blocks
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "<REDACTED>"),
    # JWTs (including compact/short segments)
    (re.compile(r"eyJ[A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]{4,}"), "<REDACTED>"),
    # sk- keys with left boundary so prose words like `risk-control-policy-v1` are NOT masked
    (re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{12,}", re.IGNORECASE), "<REDACTED>"),
    # Bearer tokens
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE), r"\1<REDACTED>"),
    # Non-Bearer Authorization header fallback
    (re.compile(r"(Authorization\s*:\s*(?!Bearer\b))([^\r\n|,;]+)", re.IGNORECASE), r"\1<REDACTED>"),
    # JSON quoted key/value pairs (handles escaped quotes inside values)
    (
        re.compile(
            r'(["\'](?:operationToken|operToken|encryptedToken|refresh_token|access_token|'
            r'token|apiKey|api_key|deviceId|device_id|installId|install_id|X-Token|sessionKey|'
            r'session_key|[A-Za-z0-9_]*secret[A-Za-z0-9_]*|[A-Za-z0-9_]*password)["\']\s*:\s*["\'])((?:[^"\\]|\\.)+)(["\'])',
            re.IGNORECASE,
        ),
        r"\1<REDACTED>\3",
    ),
    # Header/key=value plain-text occurrences (includes bare token, sessionKey, secret, password)
    (
        re.compile(
            r"(?<![A-Za-z0-9_])((?:operationToken|operToken|encryptedToken|refresh_token|access_token|"
            r"token|X-Token|apiKey|api_key|deviceId|device_id|installId|install_id|sessionKey|"
            r"session_key|[A-Za-z0-9_]*secret[A-Za-z0-9_]*|[A-Za-z0-9_]*password)\s*[:=]\s*)([^\s\"',;&|]+)",
            re.IGNORECASE,
        ),
        r"\1<REDACTED>",
    ),
    # URL query parameters carrying sensitive tokens/keys (excludes bare `key=` to avoid business false positives)
    (
        re.compile(
            r"([?&](?:token|access_token|refresh_token|api_key|apikey|auth)=)([^&#\s\"']+)",
            re.IGNORECASE,
        ),
        r"\1<REDACTED>",
    ),
    # Windows user profile paths (handles spaces before a separator or end-of-line)
    (re.compile(r"(?i)[A-Za-z]:\\Users\\[^\\/:\r\n\"'|;]+(?=\\|/|$)"), r"<USER_HOME>"),
    (re.compile(r"(?i)[A-Za-z]:/Users/[^\\/:\r\n\"'|;]+(?=\\|/|$)"), r"<USER_HOME>"),
    (re.compile(r"(?i)[A-Za-z]:\\Users\\[^\\/\s\"':;,)]+"), r"<USER_HOME>"),
    (re.compile(r"(?i)[A-Za-z]:/Users/[^\\/\s\"':;,)]+"), r"<USER_HOME>"),
)


def _redact_cookie_header(match: re.Match[str]) -> str:
    prefix = match.group(1)
    body = match.group(2)
    masked = _COOKIE_PAIR_VAL_RE.sub(r"\1<REDACTED>", body)
    if masked == body:
        masked = re.sub(r"^[^;|]+", "<REDACTED>", body)
    return prefix + masked


def redact_sensitive(text: str) -> str:
    """Best-effort text redactor for JWTs, keys, Bearer/cookie/JSON tokens, device IDs, and user paths."""
    cleaned = str(text or "")
    cleaned = _COOKIE_HEADER_RE.sub(_redact_cookie_header, cleaned)
    for pat, repl in _SENSITIVE_PATTERNS:
        cleaned = pat.sub(repl, cleaned)
    return cleaned


_PRIVACY_PREFLIGHT_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("private_key_pem", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("jwt_token", re.compile(r"eyJ[A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]{4,}")),
    ("api_key_sk", re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{12,}", re.IGNORECASE)),
    ("bearer_header", None),  # evaluated by _bearer_header_finding
    (
        "credential_assignment",
        re.compile(
            r"(?<![A-Za-z0-9_])(?:operationToken|operToken|encryptedToken|refresh_token|access_token|"
            r"api_key|apiKey|sessionKey|session_key|[A-Za-z0-9_]*secret[A-Za-z0-9_]*|[A-Za-z0-9_]*password)\s*[:=]\s*['\"]?[^\s\"',;&|]{4,}",
            re.IGNORECASE,
        ),
    ),
    (
        "cookie_token",
        re.compile(
            r"(?:Set-Cookie|Cookie)\s*[:=][^\r\n]*(?:operationToken|operToken|session|token)\s*=",
            re.IGNORECASE,
        ),
    ),
)



_BEARER_CANDIDATE_RE = re.compile(r"Bearer\s+([A-Za-z0-9._~+/=-]+)", re.IGNORECASE)
_BEARER_TRAILING_PUNCT = ".,;:!?)]}\"'"


def _bearer_token_is_secret(token: str) -> bool:
    """True for credential-like Bearer values; false for ordinary English words."""
    stripped = token.rstrip(_BEARER_TRAILING_PUNCT)
    if len(stripped) < 6:
        return False
    if any(ch.isdigit() for ch in stripped):
        return True
    if any(ch in "._~+/=-" for ch in stripped):
        return True
    if not stripped.isalpha():
        return True
    has_lower = any(ch.islower() for ch in stripped)
    has_upper = any(ch.isupper() for ch in stripped)
    if has_lower and has_upper:
        title_case = stripped[0].isupper() and stripped[1:].islower()
        if not title_case:
            flips = sum(a.islower() != b.islower() for a, b in zip(stripped, stripped[1:]))
            if flips >= 2 and len(stripped) >= 8:
                return True
    vowels = sum(ch.lower() in "aeiouy" for ch in stripped)
    if len(stripped) >= 10 and vowels == 0:
        return True
    return False


def _bearer_header_finding(text: str) -> bool:
    return any(_bearer_token_is_secret(match.group(1)) for match in _BEARER_CANDIDATE_RE.finditer(text))


class PrivacyPreflightError(PermissionError):
    """Raised when outbound prompt text or shared-file content contains potential secrets."""

    def __init__(self, findings: Tuple[str, ...]) -> None:
        self.findings = tuple(findings)
        summary = ", ".join(self.findings) if self.findings else "sensitive_pattern"
        super().__init__(f"Privacy preflight blocked outbound content (categories: {summary}; raw text omitted)")


def preflight_prompt_privacy(text: str) -> Tuple[bool, Tuple[str, ...]]:
    """Return (is_clean, finding_categories) without ever echoing matched secrets."""
    raw = str(text or "")
    hits: List[str] = []
    for label, pat in _PRIVACY_PREFLIGHT_PATTERNS:
        if label == "bearer_header":
            if _bearer_header_finding(raw):
                hits.append(label)
            continue
        if pat is not None and pat.search(raw):
            hits.append(label)
    return (len(hits) == 0, tuple(hits))


def assert_privacy_clean(text: str) -> None:
    """Raise PrivacyPreflightError if text matches any credential/secret pattern."""
    clean, findings = preflight_prompt_privacy(text)
    if not clean:
        raise PrivacyPreflightError(findings)


def redact_obj(obj: Any) -> Any:
    """Recursively redact sensitive dict keys and string values without mutating the input."""
    if isinstance(obj, dict):
        out: Dict[Any, Any] = {}
        for k, v in obj.items():
            key_norm = str(k).strip().lower()
            if key_norm in _SENSITIVE_KEY_NAMES:
                out[k] = "<REDACTED>"
            else:
                out[k] = redact_obj(v)
        return out
    if isinstance(obj, list):
        return [redact_obj(x) for x in obj]
    if isinstance(obj, tuple):
        return tuple(redact_obj(x) for x in obj)
    if isinstance(obj, str):
        return redact_sensitive(obj)
    return obj


class GuardBlockedError(RuntimeError):
    """Raised when an upstream channel circuit breaker or rate-limit guard blocks a call."""

    def __init__(self, message: str, retry_after_s: float = 0.0, *, code: str = "circuit_open") -> None:
        super().__init__(redact_sensitive(message))
        self.code = code
        self.retry_after_s = float(max(0.0, retry_after_s))


class SyntheticProbeBlockedError(PermissionError):
    """Raised when code attempts a synthetic chat probe on a protected channel."""

    def __init__(self, message: str) -> None:
        super().__init__(redact_sensitive(message))
        self.code = "synthetic_probe_blocked"


def _require_int(name: str, value: Any, *, min_val: int, max_val: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer (got {type(value).__name__})")
    if value < min_val or value > max_val:
        raise ValueError(f"{name} must be in [{min_val}, {max_val}] (got {value})")
    return value


def _require_finite_float(name: str, value: Any, *, min_val: float, max_val: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number (got {type(value).__name__})")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be finite (got {value!r})")
    if fval < min_val or fval > max_val:
        raise ValueError(f"{name} must be in [{min_val}, {max_val}] (got {fval})")
    return fval


@dataclass(frozen=True)
class UpstreamRiskPolicy:
    """Immutable per-channel upstream risk-control policy."""

    channel: str
    transport_mode: str
    max_concurrency: int
    max_per_minute: int
    auth_failure_threshold: int = 3
    cooldown_s: float = 600.0
    rate_limit_cooldown_s: float = 30.0
    acquire_timeout_s: float = 30.0
    allow_synthetic_probe: bool = False
    auto_route_allowed: bool = False
    abort_on_moderation: bool = True
    authorization_status: str = "unknown"
    notes: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.channel, str) or not self.channel.strip():
            raise ValueError("channel must be a non-empty string")
        if self.transport_mode not in VALID_TRANSPORT_MODES:
            raise ValueError(
                f"Invalid transport_mode '{self.transport_mode}'; expected one of {VALID_TRANSPORT_MODES}"
            )
        if self.authorization_status not in VALID_AUTHORIZATION_STATES:
            raise ValueError(
                f"Invalid authorization_status '{self.authorization_status}'; expected one of {VALID_AUTHORIZATION_STATES}"
            )
        _require_int("max_concurrency", self.max_concurrency, min_val=1, max_val=32)
        _require_int("max_per_minute", self.max_per_minute, min_val=0, max_val=600)
        _require_int("auth_failure_threshold", self.auth_failure_threshold, min_val=1, max_val=20)
        _require_finite_float("cooldown_s", self.cooldown_s, min_val=0.0, max_val=86400.0)
        _require_finite_float("rate_limit_cooldown_s", self.rate_limit_cooldown_s, min_val=0.0, max_val=3600.0)
        _require_finite_float("acquire_timeout_s", self.acquire_timeout_s, min_val=0.05, max_val=300.0)

    def to_public_dict(self) -> Dict[str, Any]:
        """Return non-sensitive policy summary suitable for status output."""
        return {
            "channel": self.channel,
            "transport_mode": self.transport_mode,
            "authorization_status": self.authorization_status,
            "max_concurrency": self.max_concurrency,
            "max_per_minute": self.max_per_minute,
            "auth_failure_threshold": self.auth_failure_threshold,
            "cooldown_s": float(self.cooldown_s),
            "rate_limit_cooldown_s": float(self.rate_limit_cooldown_s),
            "acquire_timeout_s": float(self.acquire_timeout_s),
            "allow_synthetic_probe": bool(self.allow_synthetic_probe),
            "auto_route_allowed": bool(self.auto_route_allowed),
            "abort_on_moderation": bool(self.abort_on_moderation),
            "notes": list(self.notes),
        }


CHANNEL_RISK_POLICIES: Dict[str, UpstreamRiskPolicy] = {
    "openai": UpstreamRiskPolicy(
        channel="openai",
        transport_mode="official_api",
        authorization_status="approved",
        max_concurrency=8,
        max_per_minute=120,
        auth_failure_threshold=3,
        cooldown_s=300.0,
        rate_limit_cooldown_s=30.0,
        acquire_timeout_s=30.0,
        allow_synthetic_probe=False,
        auto_route_allowed=True,
        abort_on_moderation=True,
        notes=("byok_official_api", "no_synthetic_chat_probe"),
    ),
    "xai": UpstreamRiskPolicy(
        channel="xai",
        transport_mode="official_api",
        authorization_status="approved",
        max_concurrency=8,
        max_per_minute=120,
        auth_failure_threshold=3,
        cooldown_s=300.0,
        rate_limit_cooldown_s=30.0,
        acquire_timeout_s=30.0,
        allow_synthetic_probe=False,
        auto_route_allowed=True,
        abort_on_moderation=True,
        notes=("byok_official_api", "no_synthetic_chat_probe"),
    ),
    "deepseek": UpstreamRiskPolicy(
        channel="deepseek",
        transport_mode="official_api",
        authorization_status="approved",
        max_concurrency=8,
        max_per_minute=120,
        auth_failure_threshold=3,
        cooldown_s=300.0,
        rate_limit_cooldown_s=30.0,
        acquire_timeout_s=30.0,
        allow_synthetic_probe=False,
        auto_route_allowed=True,
        abort_on_moderation=True,
        notes=("byok_official_api", "no_synthetic_chat_probe"),
    ),
    "openrouter": UpstreamRiskPolicy(
        channel="openrouter",
        transport_mode="official_api",
        authorization_status="approved",
        max_concurrency=8,
        max_per_minute=120,
        auth_failure_threshold=3,
        cooldown_s=300.0,
        rate_limit_cooldown_s=30.0,
        acquire_timeout_s=30.0,
        allow_synthetic_probe=False,
        auto_route_allowed=True,
        abort_on_moderation=True,
        notes=("byok_official_api", "no_synthetic_chat_probe"),
    ),
    "stepfun": UpstreamRiskPolicy(
        channel="stepfun",
        transport_mode="official_api",
        authorization_status="approved",
        max_concurrency=5,
        max_per_minute=60,
        auth_failure_threshold=3,
        cooldown_s=300.0,
        rate_limit_cooldown_s=30.0,
        acquire_timeout_s=30.0,
        allow_synthetic_probe=False,
        auto_route_allowed=True,
        abort_on_moderation=True,
        notes=("byok_official_api", "no_synthetic_chat_probe"),
    ),
    "ollama": UpstreamRiskPolicy(
        channel="ollama",
        transport_mode="official_api",
        authorization_status="approved",
        max_concurrency=4,
        max_per_minute=240,
        auth_failure_threshold=3,
        cooldown_s=60.0,
        rate_limit_cooldown_s=10.0,
        acquire_timeout_s=30.0,
        allow_synthetic_probe=False,
        auto_route_allowed=True,
        abort_on_moderation=True,
        notes=("local_loopback_inference", "no_synthetic_chat_probe"),
    ),
    "opencode": UpstreamRiskPolicy(
        channel="opencode",
        transport_mode="official_cli",
        authorization_status="approved",
        max_concurrency=4,
        max_per_minute=60,
        auth_failure_threshold=3,
        cooldown_s=300.0,
        rate_limit_cooldown_s=30.0,
        acquire_timeout_s=30.0,
        allow_synthetic_probe=False,
        auto_route_allowed=True,
        abort_on_moderation=True,
        notes=("official_cli_adapter", "no_synthetic_chat_probe"),
    ),
    "custom": UpstreamRiskPolicy(
        channel="custom",
        transport_mode="official_api",
        authorization_status="approved",
        max_concurrency=4,
        max_per_minute=60,
        auth_failure_threshold=3,
        cooldown_s=300.0,
        rate_limit_cooldown_s=30.0,
        acquire_timeout_s=30.0,
        allow_synthetic_probe=False,
        auto_route_allowed=True,
        abort_on_moderation=True,
        notes=("user_configured_endpoint", "no_synthetic_chat_probe"),
    ),
}


def get_channel_policy(channel: str) -> Optional[UpstreamRiskPolicy]:
    key = str(channel or "").strip().lower().replace("-", "_")
    return CHANNEL_RISK_POLICIES.get(key)


class GuardLease:
    """Single-use, generation-bound terminal-outcome lease for one guarded request."""

    def __init__(self, guard: "UpstreamRiskGuard", *, generation: int, is_half_open: bool) -> None:
        self._guard = guard
        self.generation = int(generation)
        self.is_half_open = bool(is_half_open)
        self._settling = False
        self._settled = False
        self._lock = threading.Lock()

    @property
    def settled(self) -> bool:
        with self._lock:
            return self._settled or self._settling

    def _settle(self, fn: Callable[[], None]) -> None:
        with self._lock:
            if self._settled or self._settling:
                return
            self._settling = True
        try:
            fn()
        except BaseException:
            # Guarantee half-open ownership release even if argument conversion or settlement raises.
            with contextlib.suppress(BaseException):
                self._guard._emergency_release_half_open(self, reason="half-open settlement exception")
            with self._lock:
                self._settled = True
                self._settling = False
            raise
        else:
            with self._lock:
                self._settled = True
                self._settling = False

    def assert_still_valid(self) -> None:
        """Re-check circuit generation, open state, and rate-limit window before actual dispatch."""
        self._guard._verify_lease(self)

    def observe_success(self) -> None:
        self._settle(lambda: self._guard._settle_success(self))

    def observe_auth_failure(self, status_code: int = 401) -> None:
        self._settle(lambda: self._guard._settle_auth_failure(self, int(status_code)))

    def observe_rate_limit(self, retry_after_s: Optional[float] = None) -> None:
        self._settle(lambda: self._guard._settle_rate_limit(self, retry_after_s))

    def observe_moderation(self) -> None:
        self._settle(lambda: self._guard._settle_moderation(self))

    def observe_error(self, status_code: int = 500) -> None:
        self._settle(lambda: self._guard._settle_non_auth_error(self, int(status_code)))

    def _settle_unobserved(self) -> None:
        self._settle(lambda: self._guard._settle_non_auth_error(self, 0))


class UpstreamRiskGuard:
    """In-process concurrency cap, sliding per-minute rate limit, and generation-bound breaker."""

    def __init__(
        self,
        policy: UpstreamRiskPolicy,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.policy = policy
        self.max_concurrent = policy.max_concurrency
        self.max_per_minute = policy.max_per_minute
        self.failure_threshold = policy.auth_failure_threshold
        self.cooldown_s = float(policy.cooldown_s)
        self.rate_limit_cooldown_s = float(policy.rate_limit_cooldown_s)
        self.acquire_timeout_s = float(policy.acquire_timeout_s)
        self._clock = clock
        self._sleeper = sleeper
        self._lock = threading.Lock()
        self._sem = threading.BoundedSemaphore(self.max_concurrent)
        self._tls = threading.local()
        self._window_hits: List[float] = []
        self._consecutive_auth_failures = 0
        self._open_until = 0.0
        self._rate_limit_until = 0.0
        self._half_open_in_flight = False
        self._generation = 0
        self._last_reason = ""

    def assert_not_synthetic_probe(self, is_probe: bool = False) -> None:
        if is_probe and not self.policy.allow_synthetic_probe:
            raise SyntheticProbeBlockedError(
                f"Channel '{self.policy.channel}' blocks synthetic chat probes (allow_synthetic_probe=False)"
            )

    def _circuit_state_locked(self, now: float) -> str:
        if self._open_until <= 0.0:
            return "closed"
        if math.isinf(self._open_until) or now < self._open_until:
            return "open"
        return "half_open"

    def _remaining_open_s_locked(self, now: float) -> float:
        if math.isinf(self._open_until):
            return self.cooldown_s
        return max(0.0, self._open_until - now)

    def check(self) -> None:
        """Read-only admission check (side-effect-free; never claims half-open ownership)."""
        with self._lock:
            now = self._clock()
            state = self._circuit_state_locked(now)
            if state == "open":
                rem = self._remaining_open_s_locked(now)
                raise GuardBlockedError(
                    f"Channel '{self.policy.channel}' circuit open ({self._last_reason}); retry in {int(rem) + 1}s",
                    retry_after_s=rem,
                    code="circuit_open",
                )
            if state == "half_open" and self._half_open_in_flight:
                raise GuardBlockedError(
                    f"Channel '{self.policy.channel}' already has a half-open probe in flight",
                    retry_after_s=self.cooldown_s,
                    code="half_open_busy",
                )
            if self._rate_limit_until > now:
                rem = self._rate_limit_until - now
                raise GuardBlockedError(
                    f"Channel '{self.policy.channel}' is in rate-limit backoff; retry in {int(rem) + 1}s",
                    retry_after_s=rem,
                    code="rate_limited",
                )

    def _reopen_cooldown_locked(self, reason: str, now: float) -> None:
        self._half_open_in_flight = False
        self._generation += 1
        self._last_reason = reason
        self._open_until = now + self.cooldown_s

    def _emergency_release_half_open(self, lease: GuardLease, *, reason: str) -> None:
        with self._lock:
            if lease.is_half_open and lease.generation == self._generation:
                # Always release half-open ownership and bump generation BEFORE calling clock().
                self._half_open_in_flight = False
                self._generation += 1
                self._last_reason = reason
                try:
                    now = self._clock()
                    if not math.isfinite(float(now)):
                        self._open_until = float("inf")
                    else:
                        self._open_until = float(now) + self.cooldown_s
                except BaseException:
                    # Keep conservative block if clock cannot supply a trustworthy timestamp.
                    self._open_until = float("inf")

    def _verify_lease(self, lease: GuardLease) -> None:
        with self._lock:
            now = self._clock()
            state = self._circuit_state_locked(now)
            if lease.generation < self._generation or state == "open":
                rem = self._remaining_open_s_locked(now) if state == "open" else 0.0
                raise GuardBlockedError(
                    f"Channel '{self.policy.channel}' pre-dispatch check failed (circuit open or stale generation)",
                    retry_after_s=rem,
                    code="circuit_open",
                )
            if self._rate_limit_until > now:
                rem = self._rate_limit_until - now
                raise GuardBlockedError(
                    f"Channel '{self.policy.channel}' is in rate-limit backoff; retry in {int(rem) + 1}s",
                    retry_after_s=rem,
                    code="rate_limited",
                )

    def _settle_success(self, lease: GuardLease) -> None:
        with self._lock:
            # Late success from an older generation MUST NOT close a newer circuit.
            if lease.generation < self._generation:
                return
            self._consecutive_auth_failures = 0
            self._open_until = 0.0
            self._half_open_in_flight = False
            self._last_reason = ""

    def _settle_auth_failure(self, lease: GuardLease, status_code: int) -> None:
        with self._lock:
            now = self._clock()
            if lease.is_half_open and lease.generation == self._generation:
                self._consecutive_auth_failures += 1
                self._reopen_cooldown_locked(
                    f"half-open probe rejected (HTTP {status_code})",
                    now,
                )
                return
            if lease.generation < self._generation and self._circuit_state_locked(now) == "open":
                return
            self._consecutive_auth_failures += 1
            self._last_reason = f"{self._consecutive_auth_failures} consecutive auth failures (HTTP {status_code})"
            if self._consecutive_auth_failures >= self.failure_threshold:
                self._reopen_cooldown_locked(self._last_reason, now)

    def _settle_rate_limit(self, lease: GuardLease, retry_after_s: Optional[float]) -> None:
        with self._lock:
            now = self._clock()
            backoff = self.rate_limit_cooldown_s
            if retry_after_s is not None and math.isfinite(float(retry_after_s)):
                backoff = max(0.0, min(3600.0, float(retry_after_s)))
            self._rate_limit_until = max(self._rate_limit_until, now + backoff)
            if lease.is_half_open and lease.generation == self._generation:
                self._reopen_cooldown_locked("half-open probe hit rate limit (HTTP 429)", now)

    def _settle_moderation(self, lease: GuardLease) -> None:
        with self._lock:
            now = self._clock()
            if lease.is_half_open and lease.generation == self._generation:
                self._reopen_cooldown_locked("half-open probe blocked by moderation", now)

    def _settle_non_auth_error(self, lease: GuardLease, status_code: int) -> None:
        with self._lock:
            now = self._clock()
            if lease.is_half_open and lease.generation == self._generation:
                detail = f"HTTP {status_code}" if status_code else "unobserved/interrupted"
                self._reopen_cooldown_locked(f"half-open probe failed ({detail})", now)

    def observe(self, status_code: int) -> None:
        """Backwards-compatible status observer; cannot close an open/half-open circuit without a GuardLease."""
        code = int(status_code)
        with self._lock:
            now = self._clock()
            if code in (401, 403):
                self._consecutive_auth_failures += 1
                self._last_reason = f"{self._consecutive_auth_failures} consecutive auth failures (HTTP {code})"
                if self._consecutive_auth_failures >= self.failure_threshold:
                    self._reopen_cooldown_locked(self._last_reason, now)
            elif code == 429:
                self._rate_limit_until = max(self._rate_limit_until, now + self.rate_limit_cooldown_s)
            elif 200 <= code < 400:
                if self._circuit_state_locked(now) == "closed":
                    self._consecutive_auth_failures = 0
                    self._last_reason = ""

    def reset(self, *, clear_window: bool = False) -> None:
        """Reset circuit-breaker state; preserves sliding rate window by default."""
        with self._lock:
            self._consecutive_auth_failures = 0
            self._open_until = 0.0
            self._rate_limit_until = 0.0
            self._half_open_in_flight = False
            self._generation += 1
            self._last_reason = ""
            if clear_window:
                self._window_hits.clear()

    def _acquire_lease(self, deadline: float) -> GuardLease:
        while True:
            wait_s = 0.0
            with self._lock:
                now = self._clock()
                state = self._circuit_state_locked(now)
                if state == "open":
                    rem = self._remaining_open_s_locked(now)
                    raise GuardBlockedError(
                        f"Channel '{self.policy.channel}' circuit open ({self._last_reason}); retry in {int(rem) + 1}s",
                        retry_after_s=rem,
                        code="circuit_open",
                    )
                if state == "half_open" and self._half_open_in_flight:
                    raise GuardBlockedError(
                        f"Channel '{self.policy.channel}' already has a half-open probe in flight",
                        retry_after_s=self.cooldown_s,
                        code="half_open_busy",
                    )
                if self._rate_limit_until > now:
                    rem = self._rate_limit_until - now
                    raise GuardBlockedError(
                        f"Channel '{self.policy.channel}' is in rate-limit backoff; retry in {int(rem) + 1}s",
                        retry_after_s=rem,
                        code="rate_limited",
                    )
                if now >= deadline:
                    raise GuardBlockedError(
                        f"Channel '{self.policy.channel}' timed out waiting for rate-limit window",
                        retry_after_s=0.0,
                        code="acquire_timeout",
                    )
                if self.max_per_minute > 0:
                    self._window_hits = [t for t in self._window_hits if now - t < 60.0]
                    if len(self._window_hits) >= self.max_per_minute:
                        wait_s = max(0.05, 60.0 - (now - self._window_hits[0]))
                    else:
                        self._window_hits.append(now)
                        is_half = state == "half_open"
                        if is_half:
                            self._half_open_in_flight = True
                        return GuardLease(self, generation=self._generation, is_half_open=is_half)
                else:
                    is_half = state == "half_open"
                    if is_half:
                        self._half_open_in_flight = True
                    return GuardLease(self, generation=self._generation, is_half_open=is_half)

            remaining = deadline - self._clock()
            if remaining <= 0:
                raise GuardBlockedError(
                    f"Channel '{self.policy.channel}' timed out waiting for rate-limit window",
                    retry_after_s=wait_s,
                    code="acquire_timeout",
                )
            self._sleeper(min(wait_s, remaining, 5.0))

    @contextlib.contextmanager
    def slot(self, *, is_probe: bool = False):
        self.assert_not_synthetic_probe(is_probe=is_probe)
        if getattr(self._tls, "depth", 0) > 0:
            raise GuardBlockedError(
                f"Channel '{self.policy.channel}' detected reentrant slot() call on same thread",
                code="reentrant_slot",
            )
        deadline = self._clock() + self.acquire_timeout_s
        if not self._sem.acquire(timeout=self.acquire_timeout_s):
            raise GuardBlockedError(
                f"Channel '{self.policy.channel}' timed out waiting for concurrency slot",
                retry_after_s=1.0,
                code="concurrency_timeout",
            )
        lease: Optional[GuardLease] = None
        self._tls.depth = getattr(self._tls, "depth", 0) + 1
        try:
            lease = self._acquire_lease(deadline)
            yield lease
        finally:
            try:
                if lease is not None and not lease.settled:
                    lease._settle_unobserved()
            finally:
                self._tls.depth = max(0, getattr(self._tls, "depth", 1) - 1)
                self._sem.release()

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            now = self._clock()
            state = self._circuit_state_locked(now)
            return {
                "channel": self.policy.channel,
                "transport_mode": self.policy.transport_mode,
                "authorization_status": self.policy.authorization_status,
                "max_concurrency": self.max_concurrent,
                "max_per_minute": self.max_per_minute,
                "allow_synthetic_probe": bool(self.policy.allow_synthetic_probe),
                "auto_route_allowed": bool(self.policy.auto_route_allowed),
                "circuit_state": state,
                "circuit_open": state == "open",
                "open_indefinite": math.isinf(self._open_until),
                "half_open_in_flight": bool(self._half_open_in_flight),
                "rate_limited": self._rate_limit_until > now,
                "consecutive_auth_failures": self._consecutive_auth_failures,
                "generation": self._generation,
            }
