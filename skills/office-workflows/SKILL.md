---
name: office-workflows
description: Structured engineering workflows for read-only investigation, context-isolated Goldfish code review, and verified completion reporting.
---

# Engineering Review & Verification Workflows

1. **Read-Only Evidence First**: Inspect exact line ranges before proposing changes; never leak API keys, bearer tokens, or private paths.
2. **Goldfish Blind Review**: Invoke `aihub_squad(preset="goldfish")` passing only sliced files / `git diff` + objective acceptance criteria (no author narrative) to catch subtle contract and edge-case bugs.
3. **Verify Before Finish**: Re-run `python -B -m py_compile` and `python -B -m unittest discover -s tests -p "test_*.py"` after every final edit, reporting exact pass/fail counts honestly.
