# AIHub-OSS — Zero-Dependency Multi-Provider AI Router, SSE Gateway, MCP Server & Evaluation Harness

[![CI](https://github.com/MisakaMonshin/aihub-os/actions/workflows/ci.yml/badge.svg)](https://github.com/MisakaMonshin/aihub-os/actions/workflows/ci.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)
![Dependencies: Zero](https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-brightgreen)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**AIHub-OSS** is a lightweight, self-contained **Python 3.12 standard-library** AI orchestration hub built for reliable multi-model engineering workflows across **xAI Grok**, **OpenAI**, **DeepSeek**, **OpenRouter**, **StepFun**, **local Ollama**, **OpenCode CLI**, and custom OpenAI-compatible endpoints.

> 简体中文简介：零三方依赖（纯 Python 3.12 标准库）的多模型智能路由网关与工程协作中枢，原生支持 **xAI Grok**、OpenAI、DeepSeek、Ollama 与 OpenCode，内置语义档位降级与熔断器、文件锁原子账本、OpenAI 兼容 SSE 网关、12 工具 stdio MCP Server、两阶段并行审查（含 **Goldfish 零历史盲审**）及 `pass_majority@k` 客观基准评测套件。

---

## Architecture Overview

```mermaid
flowchart LR
    Client["IDE / CLI / OpenAI SDK / MCP Client"]
    Proxy["openai_proxy.py (:8787 HTTP + SSE)"]
    MCP["aihub_mcp.py (JSON-RPC 2.0 stdio)"]
    Router["router.py (Semantic Tiers: free / flash / pro / flagship)"]
    Ledger["ledger.py (Locked JSONL + Atomic health.json + TTFT / tok/s)"]
    Squad["squad.py (Parallel Workers + Goldfish Blind Review + Lead Filter)"]
    Bench["eval_bench.py (pass_majority@k, Fake-Tool Leak & Negative Controls)"]
    Providers["Standard Adapters: xAI Grok · OpenAI · DeepSeek · OpenRouter · Ollama · StepFun · OpenCode"]

    Client --> Proxy --> Router
    Client --> MCP --> Router
    MCP --> Squad
    Squad --> Router
    Bench --> Providers
    Router --> Ledger
    Router --> Providers
```

---

## Key Engineering Highlights

- **Zero External Runtime Dependencies**: Built strictly on Python 3.12 stdlib (`urllib`, `http.server`, `concurrent.futures`, `json`, `threading`, `ctypes`/`msvcrt`/`fcntl`) — instant clone-and-run without heavy SDK lock-in.
- **Semantic Tier Routing & Self-Healing Circuit Breakers (`router.py` + `ledger.py`)**:
  - Maps high-level intent (`free`, `flash`, `pro`, `flagship`) to ordered fallback chains with time-window expiry gating and deadline budgets.
  - Records route failures with exponential backoff cooldowns (`health.json`) via cross-process advisory locks (`msvcrt`/`fcntl`), PID/thread-isolated temporary writes + atomic `os.replace()`, and automatic backup/recovery if state files are corrupted.
  - Isolates ledger I/O failures from upstream dispatch so storage hiccups never trigger duplicate LLM billing.
- **Streaming Telemetry (`TTFT` & Generation `tok/s`)**:
  - Incremental SSE chunk parser captures real first-token latency (`ttft_ms`), active generation speed (`tok_s`), end-to-end throughput (`e2e_tok_s`), and guards against buffered whole-response flushes skewing streaming benchmarks.
- **Local OpenAI-Compatible HTTP + SSE Gateway (`openai_proxy.py`)**:
  - Binds strictly to loopback (`127.0.0.1` / `localhost` / `::1`). Auth is required by default: set `AIHUB_PROXY_API_KEY` or let startup mint an ephemeral local Bearer token. DANGEROUS escape hatch: `--allow-unauthenticated` disables Bearer checks (loopback only; never expose). Browser `Origin` values are denied unless listed in comma-separated `AIHUB_PROXY_ALLOWED_ORIGINS` (no `*`). CLI/SDK requests with no `Origin` are allowed when authenticated. OPTIONS preflight enforces Origin/Host but cannot carry Authorization. Virtual `tier/*` models, `/v1/models`, `/v1/images/generations`, and deadline-aware SSE keepalive pings remain available.
  - **Plain-text routing proxy**: this gateway routes plain-text chat only. It does not pass IDE `tools` / `tool_calls` (nor `temperature` / `max_tokens`) through to upstreams, and it never returns `tool_calls`. Multi-turn `messages` keep their `system` / `user` / `assistant` role structure when sent to OpenAI-compatible upstreams; the OpenCode CLI backend receives one plain-text transcript with role labels instead. A message whose `role` is anything else (for example `tool` or `function`) is rejected with HTTP 400 and a clear error; it is never silently rewritten to `user`. Image requests (messages containing `image_url`) stay on the vision path, which has no messages channel, so the vision backend receives one role-labeled plain-text transcript (`[role]` followed by the content) instead of structured messages. The proxy path does not prepend the `INLINE_ONLY_RULE` worker preamble. SSE is not true upstream streaming: the proxy waits for the full completion, sends keepalive comments meanwhile, then emits the finished text in chunks.
- **Native Stdio MCP Server (`aihub_mcp.py`)**:
  - Exposes 12 JSON-RPC 2.0 tools (`aihub_ask`, `aihub_crew`, `aihub_squad`, `aihub_status`, `aihub_ledger`, `aihub_vision`, `aihub_generate_image`, `academy_*`) with strict single-source JSON Schemas (`additionalProperties: false`, explicit enums, and numeric bounds).
- **Two-Stage Hierarchical Squads & `goldfish` Zero-History Blind Review (`squad.py`)**:
  - Fans out orthogonal review lenses (`correctness`, `concurrency`, `security`, `tests`) concurrently across a provider, then funnels findings through a Team Lead synthesizer (`basic_approved`, `rejected_or_filtered`, `core_for_principal`) to keep the orchestrator's context clean.
  - Includes a **`goldfish`** preset that strips author narratives and passes only line-numbered file slices/diffs and objective criteria to prevent confirmation bias.
- **SSRF-Safe Multimodal Engine (`multimodal.py`)**:
  - Validates local raster images via magic bytes (`PNG`/`JPEG`/`GIF`/`WEBP`/`BMP`), enforces 15 MB / 4-image caps, rejects remote `http(s)://`/`file://` input URLs to eliminate SSRF, and writes generated outputs atomically.
- **Upstream Risk-Control & Privacy Preflight Guard (`upstream_guard.py`)**:
  - Zero-dependency per-channel policy guard enforcing concurrency caps, sliding per-minute rate limits, synthetic-probe blocking, and generation-fenced half-open circuit recovery (with conservative fail-closed handling on clock errors).
  - Includes `redact_sensitive()` / `redact_obj()` and `preflight_prompt_privacy()` / `assert_privacy_clean()` to catch accidental secret leaks before outbound dispatch without echoing matched tokens.
- **Objective Calibration Benchmark Harness (`eval_bench.py` + `benchmarks/golden_v1.json`)**:
  - Runs 40-task deterministic checks across coding, reasoning, structured JSON, and adversarial formatting, measuring pass rate, `pass_majority@k`, simulated `<tool_call>` leak detection, and latency.

---

## Quickstart

### 1. Configure Environment Variables (Optional / Bring Your Own Keys)

Copy `.env.example` to `.env` in the project root or current working directory. CLI entrypoints load that file with the stdlib only and never override existing process environment variables. You can also export variables directly (no keys are stored in the repository):

```powershell
# Example: Use xAI Grok + local Ollama
$env:XAI_API_KEY = "xai-your-key-here"
# Optional local fallback
$env:OLLAMA_BASE_URL = "http://127.0.0.1:11434/v1"
```

```bash
export XAI_API_KEY="xai-your-key-here"
```

### 2. CLI Dispatch & Multi-Agent Squads

```bash
# Inspect offline readiness across all adapters
python -B scripts/agent_hub.py --status --offline

# Query xAI Grok directly (with SSE streaming TTFT/tok_s metrics)
python -B scripts/openai_compat_bridge.py --provider xai --model grok-3-mini --prompt "Explain Python GIL changes in 3.13" --json

# Route automatically by semantic tier (free / flash / pro / flagship)
python -B scripts/agent_hub.py --tier pro --prompt "Audit this function for race conditions" --files scripts/ledger.py:175-230

# Run parallel Goldfish zero-history blind review squad
python -B scripts/agent_hub.py --squad --squad-platform xai --squad-preset goldfish --files scripts/router.py:300-420 --prompt "Check deadline budget and fallback error handling"
```

### 3. Start Local OpenAI-Compatible Proxy (`127.0.0.1:8787`)

Replace the placeholder with a private local token. Start the proxy in one terminal.

```powershell
$env:AIHUB_PROXY_API_KEY = "replace-with-local-token"
python -B scripts/openai_proxy.py --host 127.0.0.1 --port 8787
```

```bash
export AIHUB_PROXY_API_KEY="replace-with-local-token"
python -B scripts/openai_proxy.py --host 127.0.0.1 --port 8787
```

By default, a missing or incorrect Bearer token returns HTTP `401 Unauthorized`. If `AIHUB_PROXY_API_KEY` is unset or blank after environment loading, the CLI generates a temporary token and prints the Authorization header. Calling `create_server()` directly skips generation and returns 401 for protected requests until a key is set.

**Check local auth first.** In a second terminal, set the same token. Expect HTTP `200 OK` and a JSON model list. No upstream API key is needed.

```powershell
$env:AIHUB_PROXY_API_KEY = "replace-with-local-token"
curl.exe -i http://127.0.0.1:8787/v1/models -H "Authorization: Bearer $env:AIHUB_PROXY_API_KEY"
```

```bash
export AIHUB_PROXY_API_KEY="replace-with-local-token"
curl -i http://127.0.0.1:8787/v1/models -H "Authorization: Bearer ${AIHUB_PROXY_API_KEY}"
```

**Try chat next.** For a real completion, configure an upstream API key in the proxy environment (step 1) before starting the proxy.

```powershell
'{"model":"tier/pro","messages":[{"role":"user","content":"Hello Grok!"}],"stream":true}' |
  curl.exe http://127.0.0.1:8787/v1/chat/completions -H "Authorization: Bearer $env:AIHUB_PROXY_API_KEY" -H "Content-Type: application/json" --data-binary "@-"
```

```bash
curl http://127.0.0.1:8787/v1/chat/completions \
  -H "Authorization: Bearer ${AIHUB_PROXY_API_KEY}" \
  -H "Content-Type: application/json" \
  -d '{"model":"tier/pro","messages":[{"role":"user","content":"Hello Grok!"}],"stream":true}'
```

Troubleshooting — [Proxy 401](docs/cases/proxy_auth_doc_bug.md) · [Ledger write failures](docs/cases/ledger_io_fault_isolation.md)

### 4. Register as a Native MCP Server

```json
{
  "mcpServers": {
    "aihub": {
      "command": "python",
      "args": ["-B", "/path/to/AIHub-OSS/scripts/aihub_mcp.py"]
    }
  }
}
```

---

## Guides & Ecosystem Integrations

- [**Changelog (`CHANGELOG.md`)**](CHANGELOG.md) — Version history and milestone release notes (v2.2.0 → v2.5.1).
- [**Gemini Local MCP + Tailscale Funnel 加固版使用指南**](docs/GEMINI_LOCAL_MCP_GUIDE.md) — External companion local-project guide, retained for convenience; its implementation is not core source owned by this repository. Connect Gemini Web/Desktop/Mobile securely to a single local project directory on port `:8788` (alongside AIHub-OSS `:8787`) with OAuth 2.1 (PKCE `S256`), rate limiting, path sandboxing, Windows tray controls, and encoding hygiene tips.

---

## Verification & Offline Test Suite

All tests run 100% offline with zero network calls or API keys required:

```bash
python -B -m py_compile scripts/*.py tests/*.py
python -B -m unittest discover -s tests -p "test_*.py" -v
```

## License

[MIT](LICENSE)


Squad `basic_approved` contains grading suggestions only; it never applies code changes. Worker prompts are capped at 24,000 characters before privacy preflight. Benchmark `@reasoning` is forwarded as `reasoning_effort` to compatible APIs; provider support varies. `--limit` limits regular tasks and retains all negative controls.

CLI entrypoints load `.env` from the current directory and project root without overriding existing environment variables. Ollama defaults to `http://127.0.0.1:11434/v1`; start `ollama serve` and pull your model, or configure `OLLAMA_BASE_URL` and `OLLAMA_MODEL`. Offline readiness indicates configuration, not a successful connection. State defaults to `~/.aihub/state` (override with `AIHUB_STATE_DIR`).
