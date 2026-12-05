# Hierarchical Squad & Goldfish Blind-Review Protocol

## Two-Stage Execution Pattern
1. **Parallel Worker Fan-Out (`squad.py`)**: Bounded `ThreadPoolExecutor` dispatches orthogonal reviewer lenses (`correctness`, `concurrency`, `security`, `tests`, etc.) on a single provider.
2. **Team-Lead Synthesis**: Reconciles worker outputs into three crisp buckets:
   - `basic_approved`: Verified minor findings resolved directly.
   - `rejected_or_filtered`: Duplicate claims, hallucinations, or ungrounded assertions.
   - `core_for_principal`: Escalated P0/P1 findings with `file:line` evidence and remediation steps.

## `goldfish` Zero-History Blind Review
- Passes ONLY raw `git diff` / line-numbered source slices and objective acceptance criteria to reviewers — zero author narrative, prior hypotheses, or commit stories — eliminating confirmation bias.
