# Routing Tiers, Circuit Breakers & Telemetry Ledger

## Semantic Tier Architecture
- `free` / `0x`: Local runtimes (`ollama:llama3.2`) and free headless CLIs (`opencode`).
- `flash` / `fast`: Low-latency reasoning models (`xai:grok-3-mini`, `openai:gpt-4.1-nano`, `stepcode:step-3.7-flash`).
- `pro` / `main`: Balanced coding and analytical engines (`xai:grok-3-mini`, `deepseek:deepseek-chat`, `openai:gpt-4.1-mini`, `stepcode:step-5`).
- `flagship` / `hard`: Deep reasoning and complex engineering (`xai:grok-3`, `openai:gpt-4.1`, `deepseek:deepseek-reasoner`).

## Fault Tolerance & Atomic Persistence
- Route failures trigger `ledger.record_failure()` with exponential backoff (`base * 2^(k-1)` capped at `3600s`).
- `state/health.json` uses cross-process advisory file locks (`msvcrt.locking` / `fcntl.flock`) paired with PID/thread-isolated temporary files and atomic `os.replace()`.
- Malformed `health.json` is automatically backed up and recovered cleanly without cascading failures.
- Ledger I/O errors never trigger duplicate LLM retries or double billing.
