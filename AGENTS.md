# AIHub-OSS Developer Guidelines

- **Zero External Dependencies**: Keep all code under `scripts/` strictly within the Python 3.12 standard library.
- **No Secrets in Source Control**: Providers must be configured purely via environment variables (see `.env.example`). Never commit API keys, bearer tokens, `.env`, or runtime `state/` logs.
- **Atomic & Fault-Tolerant Persistence**: All telemetry (`state/ledger.jsonl`) and circuit-breaker state (`state/health.json`) updates must use advisory file locks + PID/thread-isolated temporary files + atomic `os.replace()`.
- **Changelog Maintenance**: Record notable feature releases, architecture changes, and critical bug fixes in `CHANGELOG.md` (reverse-chronological, zero secrets/PII).
- **Verification**: Always run `python -B -m py_compile` and `python -B -m unittest discover -s tests -p "test_*.py" -v` after edits.
