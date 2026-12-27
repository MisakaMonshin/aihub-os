# Changelog

All notable changes to **AIHub-OSS** are documented in this file.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and Semantic Versioning. No credentials, tokens, or personal information are stored here.

> 简体中文：`AIHub-OSS` 公开开源版更新记录（按版本倒序，零密钥、零隐私）。

## [2.4.0] - 2026-12-27

### Added
- `scripts/__init__.py` and explicit `[tool.setuptools.packages.find]` (`include = ["scripts"]`, `namespaces = false`) packaging configuration for clean wheel/editable installs.
- CI offline install and `aihub --status --offline` smoke verification across all five CLI entry points (`aihub`, `aihub-serve`, `aihub-mcp`, `aihub-bench`, `aihub-sync`).
- Offline test suites `tests/test_guard_integration.py` (upstream guard integration across router, proxy, and squad) and `tests/test_packaging_and_cleanup.py` (packaging layout, entry points, and retired bridge cleanup).

### Changed
- Routed StepFun traffic through the shared OpenAI-compatible adapter (`scripts/openai_compat_bridge.py`).
- Bumped package version in `pyproject.toml` from `2.3.0` to `2.4.0` and updated changelog summary link in `README.md`.

### Fixed
- Integrated `scripts/upstream_guard.py` privacy preflight and per-channel routing limits into `scripts/router.py`, `scripts/openai_proxy.py` (sanitized HTTP 400 responses), and `scripts/squad.py` to block sensitive inputs before dispatch.
- Fixed standalone Bearer token redaction in `scripts/upstream_guard.py` and prompt/file slicing behavior in `scripts/agent_hub.py`.
- Removed leftover private benchmark naming references from `benchmarks/golden_v1.json`.

### Removed
- Deleted the retired standalone `scripts/stepcode_bridge.py` and remaining references to it.

## [2.3.0] - 2026-12-26

### Added
- **Upstream risk-control & privacy preflight guard (`scripts/upstream_guard.py`)**:
  - Zero-dependency Python 3.12 stdlib engine with immutable `UpstreamRiskPolicy` definitions for `openai`, `xai`, `deepseek`, `openrouter`, `stepfun`, `ollama`, `opencode`, and `custom` (`allow_synthetic_probe=False` by default).
  - Generation-fenced `UpstreamRiskGuard` & single-use `GuardLease` state machine: concurrency semaphore, sliding per-minute rate-limit window, post-acquire circuit re-check, single-owner half-open recovery across timeouts/429/5xx/moderation/`KeyboardInterrupt`, and conservative indefinite block if the monotonic clock fails during emergency release (prevents `OverflowError` and stuck half-open locks).
  - Best-effort `redact_sensitive()` / `redact_obj()` (JWTs, `sk-`/`SK-` keys with boundary protection, Bearer/Basic headers, cookies, JSON escaped values, bare `token=`/`sessionKey=`, and user profile paths) plus `preflight_prompt_privacy()` / `assert_privacy_clean()` outbound secret blocking without echoing matched values.
- **Offline cross-platform tests (`tests/test_upstream_guard.py`)**: Covers policy validation, OSS channel policy alignment, redaction precision, privacy preflight, generation fencing, half-open recovery, sliding-window rate limits, and clock-failure emergency release.
- **Repository changelog (`CHANGELOG.md`)** and changelog maintenance guideline in `AGENTS.md`.

### Changed
- Bumped package version in `pyproject.toml` from `2.2.0` to `2.3.0`.
- Updated `README.md` with `upstream_guard.py` highlight and direct link to `CHANGELOG.md`.

## [2.2.2] - 2026-12-22

### Added
- Hardened Gemini Local MCP + Tailscale Funnel integration guide (`docs/GEMINI_LOCAL_MCP_GUIDE.md`) and updated note regarding retirement of individual OAuth in legacy `gemini-cli` (`c475cc8`, `747de9d`).

## [2.2.1] - 2026-12-05

### Added
- Cross-platform Python 3.12 GitHub Actions CI workflow (`.github/workflows/ci.yml`, `ubuntu-latest` + `windows-latest`) and README status badges (`48d6af0`).

## [2.2.0] - 2026-12-05

### Added
- Initial public release of **AIHub-OSS** (`2daa180`): zero-dependency Python 3.12 multi-provider router (`xAI Grok`, `OpenAI`, `DeepSeek`, `OpenRouter`, `StepFun`, `Ollama`, `OpenCode`), atomic locked JSONL ledger & self-healing circuit breaker, streaming `TTFT`/`tok/s` telemetry, local loopback OpenAI-compatible SSE gateway (`:8787`), 12-tool stdio MCP server, two-stage parallel squad engine with `goldfish` zero-history blind review, SSRF-safe multimodal engine, and `golden_v1` evaluation benchmark harness.
