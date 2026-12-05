---
name: ai-hub
description: >-
  Multi-provider AI orchestration with semantic tier routing (`free`/`flash`/`pro`/`flagship`),
  OpenAI-compatible SSE gateway (`aihub-serve`), stdio MCP server (`aihub-mcp`),
  parallel worker squads (`goldfish` blind review), and objective `maj@k` evaluation.
---

# AIHub-OSS Orchestration Skill

## Key Entrypoints
- `python -B scripts/agent_hub.py` (`aihub`): Unified CLI router & squad orchestrator.
- `python -B scripts/openai_proxy.py` (`aihub-serve`): Loopback OpenAI-compatible HTTP/SSE proxy on `127.0.0.1:8787`.
- `python -B scripts/aihub_mcp.py` (`aihub-mcp`): Zero-dependency JSON-RPC 2.0 stdio MCP server (12 strict-schema tools).
- `python -B scripts/eval_bench.py` (`aihub-bench`): Objective evaluation harness with `maj@k` voting and negative controls.

## Supported Standard Providers (Zero Hardcoded Secrets)
- `xai` (`XAI_API_KEY`, `grok-3-mini` / `grok-3` / `grok-2-vision-1212`)
- `openai` (`OPENAI_API_KEY`, `gpt-4.1-nano` / `gpt-4.1-mini` / `gpt-4.1`)
- `deepseek` (`DEEPSEEK_API_KEY`, `deepseek-chat` / `deepseek-reasoner`)
- `openrouter` (`OPENROUTER_API_KEY`, `openrouter/auto`)
- `ollama` (`OLLAMA_BASE_URL`, `llama3.2` local zero-key)
- `stepcode` (`STEP_API_KEY`, `step-5` / `step-3.7-flash`)
- `opencode` (headless `opencode-cli`)
- `custom` (`AIHUB_CUSTOM_BASE_URL` + `AIHUB_CUSTOM_API_KEY`)
