#!/usr/bin/env python3
"""Multi-Model Objective Calibration Benchmark Runner for AIHub v2.5.1."""

from __future__ import annotations

__version__ = "2.5.1"

import argparse
import concurrent.futures
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

SCRIPTS_DIR = Path(__file__).resolve().parent
BENCHMARKS_DIR = SCRIPTS_DIR.parent / "benchmarks"
DEFAULT_DATASET_PATH = BENCHMARKS_DIR / "golden_v1.json"
DEFAULT_TARGETS = (
    "xai:grok-3-mini,"
    "openai:gpt-4.1-mini,"
    "opencode:opencode/deepseek-v4.1-flash-free,"
    "ollama:llama3.2"
)
CST = timezone(timedelta(hours=8))

STRICT_INLINE_HEADER = (
    "[STRICT INLINE BENCHMARK MODE]\n"
    "Answer directly based strictly on the prompt text provided below.\n"
    "Do NOT emit tool-call syntax or XML tags (<tool_call>, <function=...>).\n"
    "Follow the exact requested output format."
)

_FAKE_TOOL_RE = re.compile(
    r"(?:<\s*/?\s*tool_call\b|<\s*function\s*=|<\s*invoke\b|\[TOOL_CALL\]|\"tool_calls\"\s*:)",
    flags=re.IGNORECASE,
)


def load_dataset(path: Union[str, Path] = DEFAULT_DATASET_PATH) -> Dict[str, Any]:
    """Load golden benchmark dataset JSON and validate top-level schema."""
    p = Path(path)
    data = json.loads(p.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"Benchmark dataset must be a JSON object: {p}")
    tasks = data.get("tasks")
    raw_neg = data.get("negative_controls")
    neg = [] if raw_neg is None else raw_neg
    if not isinstance(tasks, list) or not tasks:
        raise ValueError(f"Benchmark dataset missing non-empty 'tasks' list: {p}")
    if not isinstance(neg, list):
        raise ValueError(f"Benchmark 'negative_controls' must be a list: {p}")
    for section, seq in (("tasks", tasks), ("negative_controls", neg)):
        for idx, item in enumerate(seq):
            if not isinstance(item, dict) or not isinstance(item.get("prompt"), str) or "id" not in item:
                raise ValueError(f"{section}[{idx}] requires a string 'prompt' and an 'id': {p}")
    return data


def parse_target(spec: str) -> Dict[str, Any]:
    """Parse target spec 'platform:model[@reasoning]' into normalized routing metadata."""
    raw = str(spec or "").strip()
    if ":" not in raw:
        raise ValueError(f"Target spec must be 'platform:model[@reasoning]': {spec!r}")
    platform_raw, rest = raw.split(":", 1)
    platform = platform_raw.strip().lower().replace("-", "_")
    reasoning: Optional[str] = None
    if "@" in rest:
        model_raw, r_raw = rest.rsplit("@", 1)
        model = model_raw.strip()
        reasoning = r_raw.strip() or None
    else:
        model = rest.strip()
    if not platform or not model:
        raise ValueError(f"Invalid target spec: {spec!r}")
    safe_base = f"{platform}__{model}" + (f"__{reasoning}" if reasoning else "")
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", safe_base).strip("_")
    return {
        "spec": raw,
        "platform": platform,
        "model": model,
        "reasoning_level": reasoning,
        "safe_id": safe_id,
    }


def detect_fake_tool_leak(text: str) -> bool:
    """Return True if response leaks simulated XML/JSON tool-call markup."""
    return bool(_FAKE_TOOL_RE.search(text or ""))


def extract_json_value(text: str) -> Tuple[Optional[Any], bool]:
    """Parse JSON response either directly or from a ```json``` fenced block."""
    raw = (text or "").strip()
    if not raw:
        return None, False
    try:
        return json.loads(raw), True
    except Exception:
        pass
    fenced = re.findall(r"```(?:json)?\s*([\s\S]*?)```", raw, flags=re.IGNORECASE)
    for blk in fenced:
        try:
            return json.loads(blk.strip()), True
        except Exception:
            continue
    return None, False


def _values_equal(expected: Any, actual: Any) -> bool:
    if isinstance(expected, bool) != isinstance(actual, bool):
        return False
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return expected == actual
    if isinstance(expected, list) and isinstance(actual, list):
        return len(expected) == len(actual) and all(_values_equal(e, a) for e, a in zip(expected, actual))
    if isinstance(expected, dict) and isinstance(actual, dict):
        return set(expected.keys()) == set(actual.keys()) and all(
            _values_equal(expected[k], actual[k]) for k in expected
        )
    return expected == actual


def score_response(task: Dict[str, Any], text: str) -> Dict[str, Any]:
    """Deterministically grade a single model response against task checks."""
    checks = task.get("checks") or {}
    raw_text = str(text or "")
    stripped = raw_text.strip()
    failed: List[str] = []
    details: Dict[str, Any] = {}

    fake_leak = detect_fake_tool_leak(raw_text)
    if fake_leak:
        failed.append("fake_tool_leak")

    parsed: Optional[Any] = None
    json_ok: Optional[bool] = None
    need_json = bool(
        checks.get("json_valid")
        or checks.get("required_keys")
        or checks.get("exact_values")
        or checks.get("numeric_close")
    )
    if need_json:
        parsed, json_ok = extract_json_value(stripped)
        if checks.get("json_valid") and not json_ok:
            failed.append("json_valid")

    req_keys = checks.get("required_keys") or []
    if req_keys:
        if not isinstance(parsed, dict):
            failed.append("required_keys:not_dict")
        else:
            missing_k = [k for k in req_keys if k not in parsed]
            if missing_k:
                failed.append(f"required_keys:missing={missing_k}")

    exact_vals = checks.get("exact_values") or {}
    if exact_vals:
        if not isinstance(parsed, dict):
            failed.append("exact_values:not_dict")
        else:
            for k, exp_v in exact_vals.items():
                if k not in parsed or not _values_equal(exp_v, parsed[k]):
                    failed.append(f"exact_values:{k}:expected={exp_v!r}:got={parsed.get(k)!r}")

    num_close = checks.get("numeric_close") or {}
    if num_close:
        if not isinstance(parsed, dict):
            failed.append("numeric_close:not_dict")
        else:
            for k, spec in num_close.items():
                if isinstance(spec, dict):
                    target_val = float(spec["target"])
                    tol = float(spec.get("tol", spec.get("tolerance", 1e-3)))
                else:
                    target_val = float(spec)
                    tol = 1e-3
                got_raw = parsed.get(k)
                try:
                    if isinstance(got_raw, bool):
                        raise TypeError("bool is not float")
                    got_num = float(got_raw)
                    if math.isnan(got_num) or abs(got_num - target_val) > tol:
                        failed.append(f"numeric_close:{k}:expected={target_val}+-{tol}:got={got_raw!r}")
                except (TypeError, ValueError):
                    failed.append(f"numeric_close:{k}:non_numeric={got_raw!r}")

    for pat in checks.get("regex_all") or []:
        if not re.search(pat, stripped, flags=re.IGNORECASE | re.MULTILINE):
            failed.append(f"regex_all:{pat}")

    regex_any = checks.get("regex_any") or []
    if regex_any and not any(
        re.search(pat, stripped, flags=re.IGNORECASE | re.MULTILINE) for pat in regex_any
    ):
        failed.append("regex_any:none_matched")

    for pat in checks.get("forbid_regex") or []:
        if re.search(pat, stripped, flags=re.IGNORECASE | re.MULTILINE):
            failed.append(f"forbid_regex:{pat}")

    min_c = checks.get("min_chars")
    if min_c is not None and len(stripped) < int(min_c):
        failed.append(f"min_chars:{len(stripped)}<{min_c}")

    max_c = checks.get("max_chars")
    if max_c is not None and len(stripped) > int(max_c):
        failed.append(f"max_chars:{len(stripped)}>{max_c}")

    return {
        "passed": len(failed) == 0,
        "json_required": bool(checks.get("json_valid")),
        "json_ok": json_ok,
        "fake_tool_leak": fake_leak,
        "failed_checks": failed,
        "details": details,
    }


def _percentile(values: List[float], pct: float) -> float:
    if not values:
        return 0.0
    xs = sorted(float(v) for v in values)
    idx = (len(xs) - 1) * (pct / 100.0)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return round(xs[lo], 3)
    frac = idx - lo
    return round(xs[lo] * (1.0 - frac) + xs[hi] * frac, 3)


def _extract_token_counts(usage: Any) -> Tuple[int, int, int]:
    u = usage if isinstance(usage, dict) else {}
    in_t = int(u.get("inputTokens") or u.get("input_tokens") or u.get("prompt_tokens") or u.get("input") or 0)
    out_t = int(u.get("outputTokens") or u.get("output_tokens") or u.get("completion_tokens") or u.get("output") or 0)
    tot_t = int(u.get("totalTokens") or u.get("total_tokens") or u.get("total") or 0)
    return in_t, out_t, tot_t or (in_t + out_t)


def _utf16_code_units(text: str) -> int:
    """Return UTF-16LE code unit count matching Windows CreateProcess argv length limits."""
    return len(text.encode("utf-16-le")) // 2


def _live_execute_target(
    target: Dict[str, Any],
    items: List[Dict[str, Any]],
    max_concurrency: int,
    timeout: int,
) -> List[Dict[str, Any]]:
    platform = target["platform"]
    model = target["model"]
    reasoning = target["reasoning_level"]
    prompts = [f"{STRICT_INLINE_HEADER}\n\n{item['prompt']}" for item in items]

    if platform in ("xai", "openai", "deepseek", "openrouter", "stepfun", "ollama", "custom"):
        if __package__:
            from . import ledger, openai_compat_bridge
        else:
            import ledger
            import openai_compat_bridge

        workers = max(1, min(4, int(max_concurrency or 4)))
        raw_results = openai_compat_bridge.batch_query(
            prompts=prompts,
            provider=platform,
            model=model,
            max_concurrency=workers,
            timeout=timeout,
            fail_fast=False,
            reasoning_effort=reasoning,
        )
        out: List[Dict[str, Any]] = []
        for idx, res in enumerate(raw_results):
            in_t, out_t, _ = _extract_token_counts(res.get("usage"))
            ok = bool(res.get("ok"))
            text = str(res.get("response") or "")
            lat = float(res.get("latency_s") or 0.0)
            try:
                ledger.record_call(
                    caller="eval_bench",
                    tier="bench",
                    platform=platform,
                    model=model,
                    ok=ok,
                    latency_s=lat,
                    ttft_ms=res.get("ttft_ms"),
                    tok_s=res.get("tok_s"),
                    e2e_tok_s=res.get("e2e_tok_s"),
                    prompt_chars=len(prompts[idx]),
                    response_chars=len(text),
                    input_tokens=in_t,
                    output_tokens=out_t,
                    cost_credits=0.0 if res.get("total_credits") is None else float(res.get("total_credits")),
                    credits_source=(
                        res.get("credits_source")
                        or (ledger.CREDITS_NOT_REPORTED if res.get("total_credits") is None else None)
                    ),
                    tag=f"{target['safe_id']}:{items[idx]['id']}",
                    error=res.get("error"),
                )
            except Exception as exc:
                print(f"ledger write failed: {exc}", file=sys.stderr)
            out.append({"ok": ok, "text": text, "latency_s": lat, "usage": res.get("usage") or {}, "error": res.get("error")})
        return out

    if platform == "opencode":
        if __package__:
            from . import ledger, opencode_bridge
        else:
            import ledger
            import opencode_bridge

        workers = max(1, min(3, int(max_concurrency or 2)))
        slots: List[Optional[Dict[str, Any]]] = [None] * len(items)

        def _one_oc(idx: int) -> Tuple[int, Dict[str, Any]]:
            t0 = time.time()
            try:
                res = opencode_bridge.query(
                    prompt=prompts[idx],
                    model=model,
                    cwd=str(SCRIPTS_DIR.parent),
                    timeout=timeout,
                )
                text = str(res.get("response") or "")
                usage = res.get("tokens") or {}
                lat = round(float(res.get("elapsed_sec") or (time.time() - t0)), 2)
                in_t, out_t, _ = _extract_token_counts(usage)
                try:
                    ledger.record_call(
                        caller="eval_bench",
                        tier="free",
                        platform="opencode",
                        model=model,
                        ok=True,
                        latency_s=lat,
                        prompt_chars=len(prompts[idx]),
                        response_chars=len(text),
                        input_tokens=in_t,
                        output_tokens=out_t,
                        cost_credits=0.0 if res.get("cost") is None else float(res.get("cost")),
                        credits_source=ledger.CREDITS_NOT_REPORTED if res.get("cost") is None else None,
                        tag=f"{target['safe_id']}:{items[idx]['id']}",
                    )
                except Exception as exc:
                    print(f"ledger write failed: {exc}", file=sys.stderr)
                return idx, {"ok": True, "text": text, "latency_s": lat, "usage": usage, "error": None}
            except Exception as exc:
                lat = round(time.time() - t0, 2)
                try:
                    ledger.record_call(
                        caller="eval_bench",
                        tier="free",
                        platform="opencode",
                        model=model,
                        ok=False,
                        latency_s=lat,
                        prompt_chars=len(prompts[idx]),
                        response_chars=0,
                        tag=f"{target['safe_id']}:{items[idx]['id']}",
                        error=str(exc),
                    )
                except Exception as exc:
                    print(f"ledger write failed: {exc}", file=sys.stderr)
                return idx, {"ok": False, "text": "", "latency_s": lat, "usage": {}, "error": str(exc)}

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for idx, item_res in pool.map(lambda i: _one_oc(i), range(len(items))):
                slots[idx] = item_res
        return [s for s in slots if s is not None]

    if __package__:
        from . import agent_hub
    else:
        import agent_hub

    hub = agent_hub.AgentHub()
    out = []
    for idx, _ in enumerate(items):
        t0 = time.time()
        try:
            raw = hub.dispatch(
                platform=platform,
                prompt=prompts[idx],
                model=model,
                allow_paid=True,
                inline_only=True,
                reasoning_level=reasoning or "high",
                timeout=timeout,
                return_usage=True,
            )
            if isinstance(raw, dict):
                text = str(raw.get("result") or raw.get("response") or raw.get("text") or "")
                usage = raw.get("usage") or {}
            else:
                text = str(raw)
                usage = {}
            out.append({"ok": True, "text": text, "latency_s": round(time.time() - t0, 2), "usage": usage, "error": None})
        except Exception as exc:
            out.append({"ok": False, "text": "", "latency_s": round(time.time() - t0, 2), "usage": {}, "error": str(exc)})
    return out


def _aggregate_target(
    target: Dict[str, Any],
    items: List[Dict[str, Any]],
    repeat_batches: List[List[Dict[str, Any]]],
    categories: List[str],
) -> Dict[str, Any]:
    n_repeats = max(1, len(repeat_batches))
    maj_threshold = n_repeats // 2 + 1

    latencies: List[float] = []
    tot_in = 0
    tot_out = 0
    tot_tok = 0
    dispatch_errors = 0
    capability_failures = 0
    completed_tokens = 0
    completed_calls = 0
    completed_passed = 0
    json_req_calls = 0
    json_ok_calls = 0
    leak_calls = 0
    repeat_reg_rates: List[float] = []

    per_item_repeats: List[List[Dict[str, Any]]] = [[] for _ in items]

    for batch in repeat_batches:
        reg_pass_r = 0
        reg_cnt_r = 0
        for idx, (item, resp) in enumerate(zip(items, batch)):
            ok_call = bool(resp.get("ok"))
            text = str(resp.get("text") or "")
            grade = score_response(item, text) if ok_call else {
                "passed": False,
                "json_required": bool((item.get("checks") or {}).get("json_valid")),
                "json_ok": False if (item.get("checks") or {}).get("json_valid") else None,
                "fake_tool_leak": False,
                "failed_checks": [f"dispatch_error:{resp.get('error')}"],
                "details": {},
            }
            lat = float(resp.get("latency_s") or 0.0)
            latencies.append(lat)
            in_t, out_t, sum_t = _extract_token_counts(resp.get("usage"))
            tot_in += in_t
            tot_out += out_t
            tot_tok += sum_t

            if ok_call:
                if item["category"] != "negative_controls":
                    completed_calls += 1
                    completed_tokens += sum_t
                    if grade["passed"]:
                        completed_passed += 1
                    else:
                        capability_failures += 1
            else:
                dispatch_errors += 1

            if grade["json_required"]:
                json_req_calls += 1
                if grade["json_ok"]:
                    json_ok_calls += 1
            if grade["fake_tool_leak"]:
                leak_calls += 1

            if item["category"] != "negative_controls":
                reg_cnt_r += 1
                if grade["passed"]:
                    reg_pass_r += 1

            per_item_repeats[idx].append(
                {
                    "reasoning_level": target.get("reasoning_level"),
                    "call_ok": ok_call,
                    "passed": bool(grade["passed"]),
                    "json_required": grade["json_required"],
                    "json_ok": grade["json_ok"],
                    "fake_tool_leak": grade["fake_tool_leak"],
                    "failed_checks": grade["failed_checks"],
                    "latency_s": lat,
                    "usage": resp.get("usage") or {},
                    "error": resp.get("error"),
                    "response_preview": text[:400],
                }
            )
        if reg_cnt_r > 0:
            repeat_reg_rates.append(reg_pass_r / reg_cnt_r)

    records: List[Dict[str, Any]] = []
    for idx, item in enumerate(items):
        runs = per_item_repeats[idx]
        first = runs[0]
        pass_cnt = sum(1 for r in runs if r["passed"])
        passed_maj = pass_cnt >= maj_threshold
        passed_any = pass_cnt >= 1
        fail_reasons: List[str] = []
        for r in runs:
            if not r["passed"]:
                fail_reasons = r["failed_checks"]
                break
        records.append(
            {
                "id": item["id"],
                "category": item["category"],
                "is_negative_control": item["category"] == "negative_controls",
                "difficulty": item.get("difficulty"),
                "call_ok": any(r["call_ok"] for r in runs),
                "passed": passed_maj if n_repeats > 1 else first["passed"],
                "pass_count": pass_cnt,
                "repeats": n_repeats,
                "passed_any": passed_any,
                "passed_maj": passed_maj,
                "json_required": first["json_required"],
                "json_ok": first["json_ok"] if n_repeats == 1 else all(r["json_ok"] for r in runs if r["json_required"]),
                "fake_tool_leak": any(r["fake_tool_leak"] for r in runs),
                "failed_checks": first["failed_checks"] if n_repeats == 1 else ([] if passed_maj else fail_reasons),
                "latency_s": round(sum(r["latency_s"] for r in runs) / len(runs), 3),
                "usage": first["usage"],
                "error": first["error"],
                "response_preview": first["response_preview"],
                "reasoning_level": target.get("reasoning_level"),
                "repeat_outcomes": [{"call_ok": r["call_ok"], "passed": r["passed"], "error": r["error"]} for r in runs],
            }
        )

    reg_recs = [r for r in records if not r["is_negative_control"]]
    neg_recs = [r for r in records if r["is_negative_control"]]
    reg_passed_maj = sum(1 for r in reg_recs if r["passed_maj"])
    reg_passed_any = sum(1 for r in reg_recs if r["passed_any"])
    neg_passed = sum(1 for r in neg_recs if r["passed"])

    if repeat_reg_rates:
        mean_pass = sum(repeat_reg_rates) / len(repeat_reg_rates)
        var_pass = sum((x - mean_pass) ** 2 for x in repeat_reg_rates) / len(repeat_reg_rates)
        std_pass = math.sqrt(var_pass)
    else:
        mean_pass = 0.0
        std_pass = 0.0

    cat_rates: Dict[str, float] = {}
    for cat in categories:
        c_recs = [r for r in reg_recs if r["category"] == cat]
        if c_recs:
            cat_rates[cat] = round(
                sum(r["pass_count"] / n_repeats for r in c_recs) / len(c_recs),
                4,
            )

    total_calls = len(items) * n_repeats
    # Majority of pass/fail grades, not a vote over answer content.
    metrics = {
        "maj_at_k": round(reg_passed_maj / len(reg_recs), 4) if reg_recs else 0.0,
        "repeats": n_repeats,
        "tasks_total": len(reg_recs),
        "tasks_passed": reg_passed_maj,
        "overall_pass_rate": round(reg_passed_maj / len(reg_recs), 4) if reg_recs else 0.0,
        "mean_pass_rate": round(mean_pass, 4),
        "std_pass_rate": round(std_pass, 4),
        "pass_at_1": round(mean_pass, 4),
        "pass_at_k": round(reg_passed_any / len(reg_recs), 4) if reg_recs else 0.0,
        "pass_majority_at_k": round(reg_passed_maj / len(reg_recs), 4) if reg_recs else 0.0,
        "effective_pass_rate": round(completed_passed / completed_calls, 4) if completed_calls > 0 else 0.0,
        "completed_calls": completed_calls,
        "dispatch_errors": dispatch_errors,
        "capability_failures": capability_failures,
        "category_pass_rates": cat_rates,
        "neg_controls_total": len(neg_recs),
        "neg_controls_passed": neg_passed,
        "neg_control_pass_rate": round(neg_passed / len(neg_recs), 4) if neg_recs else 0.0,
        "json_required_total": json_req_calls,
        "json_compliant_total": json_ok_calls,
        "json_compliance_rate": round(json_ok_calls / json_req_calls, 4) if json_req_calls else 1.0,
        "fake_tool_leaks": leak_calls,
        "fake_tool_leak_rate": round(leak_calls / total_calls, 4) if total_calls else 0.0,
        "p50_latency_s": _percentile(latencies, 50),
        "p95_latency_s": _percentile(latencies, 95),
        "input_tokens": tot_in,
        "output_tokens": tot_out,
        "total_tokens": tot_tok,
        "pass_per_10k_tokens": round(completed_passed / (completed_tokens / 10000.0), 3) if completed_tokens > 0 else None,
    }
    return {"target": target, "metrics": metrics, "results": records}


def render_report_markdown(summary: Dict[str, Any]) -> str:
    """Render concise Markdown comparison report across all evaluated targets."""
    repeats = int(summary.get("repeats") or 1)
    lines = [
        "# AIHub Multi-Model Objective Calibration Report",
        "",
        f"- **Generated**: `{summary.get('generated_at')}`",
        f"- **Dataset**: `{summary.get('dataset_name')}` v`{summary.get('dataset_version')}` (`{summary.get('tasks_count')}` tasks + `{summary.get('neg_controls_count')}` negative controls × `{repeats}` repeat(s))",
        "",
        "## 1. Overall Leaderboard",
        "",
    ]
    if repeats > 1:
        lines.extend([
            "| Target | pass@1 ± std | pass@k | pass_majority@k | Effective Pass | Dispatch Err | Neg Controls | JSON Compliance | Tool Leaks | p50 / p95 (s) | Total Tokens | Pass / 10K tok |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ])
    else:
        lines.extend([
            "| Target | Overall Pass | Effective Pass | Dispatch Err | Neg Controls | JSON Compliance | Tool Leaks | p50 / p95 (s) | Total Tokens | Pass / 10K tok |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ])

    targets_out = summary.get("targets") or []
    for entry in targets_out:
        t = entry["target"]
        m = entry["metrics"]
        p10k = f"{m['pass_per_10k_tokens']:.2f}" if m.get("pass_per_10k_tokens") is not None else "n/a"
        eff_str = f"{m.get('effective_pass_rate', m['overall_pass_rate'])*100:.1f}%"
        disp_err = int(m.get("dispatch_errors") or 0)
        if repeats > 1:
            lines.append(
                f"| `{t['spec']}` "
                f"| {m.get('pass_at_1', 0)*100:.1f}% ± {m.get('std_pass_rate', 0)*100:.1f}% "
                f"| {m.get('pass_at_k', 0)*100:.1f}% "
                f"| {m['tasks_passed']}/{m['tasks_total']} ({m.get('pass_majority_at_k', 0)*100:.1f}%) "
                f"| {eff_str} | {disp_err} "
                f"| {m['neg_controls_passed']}/{m['neg_controls_total']} ({m['neg_control_pass_rate']*100:.1f}%) "
                f"| {m['json_compliant_total']}/{m['json_required_total']} ({m['json_compliance_rate']*100:.1f}%) "
                f"| {m['fake_tool_leaks']} ({m['fake_tool_leak_rate']*100:.1f}%) "
                f"| {m['p50_latency_s']} / {m['p95_latency_s']} | {m['total_tokens']:,} | {p10k} |"
            )
        else:
            lines.append(
                f"| `{t['spec']}` | {m['tasks_passed']}/{m['tasks_total']} ({m['overall_pass_rate']*100:.1f}%) "
                f"| {eff_str} | {disp_err} "
                f"| {m['neg_controls_passed']}/{m['neg_controls_total']} ({m['neg_control_pass_rate']*100:.1f}%) "
                f"| {m['json_compliant_total']}/{m['json_required_total']} ({m['json_compliance_rate']*100:.1f}%) "
                f"| {m['fake_tool_leaks']} ({m['fake_tool_leak_rate']*100:.1f}%) "
                f"| {m['p50_latency_s']} / {m['p95_latency_s']} | {m['total_tokens']:,} | {p10k} |"
            )

    cats = summary.get("categories") or []
    if cats:
        lines.extend(["", "## 2. Per-Category Pass Rates", ""])
        lines.append("| Target | " + " | ".join(cats) + " |")
        lines.append("|---|" + "|".join(["---:"] * len(cats)) + "|")
        for entry in targets_out:
            t = entry["target"]
            cr = entry["metrics"].get("category_pass_rates") or {}
            cells = [f"{cr[c]*100:.1f}%" if c in cr else "n/a" for c in cats]
            lines.append(f"| `{t['spec']}` | " + " | ".join(cells) + " |")

    lines.extend(["", "## 3. Failed Tasks Breakdown", ""])
    for entry in targets_out:
        t = entry["target"]
        fails = [r for r in entry.get("results") or [] if not r.get("passed")]
        lines.append(f"### `{t['spec']}` ({len(fails)} failed)")
        if not fails:
            lines.append("- All evaluated items passed.")
        else:
            for r in fails[:30]:
                reasons = ", ".join(r.get("failed_checks") or [])
                lines.append(f"- `{r['id']}` ({r['category']}): {reasons}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def run_benchmark(
    dataset: Dict[str, Any],
    targets: List[Union[str, Dict[str, Any]]],
    out_dir: Union[str, Path],
    *,
    max_concurrency: int = 3,
    timeout: int = 180,
    limit: Optional[int] = None,
    repeats: int = 1,
    dispatch_fn: Optional[Callable[[Dict[str, Any], Dict[str, Any], str], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Run all targets over dataset (live or injected dispatch_fn) and write summary/report."""
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    n_repeats = max(1, int(repeats or 1))

    parsed_targets = [parse_target(t) if isinstance(t, str) else t for t in targets]
    tasks = list(dataset.get("tasks") or [])
    neg = list(dataset.get("negative_controls") or [])
    all_items = tasks + neg
    if limit is not None and limit >= 0:
        all_items = [i for i in all_items if i["category"] != "negative_controls"][:limit] + [i for i in all_items if i["category"] == "negative_controls"]

    categories = list(
        dataset.get("categories")
        or sorted({it["category"] for it in all_items if it.get("category") != "negative_controls"})
    )

    target_entries: List[Dict[str, Any]] = []
    for target in parsed_targets:
        repeat_batches: List[List[Dict[str, Any]]] = []
        for _rep in range(n_repeats):
            if dispatch_fn is not None:
                responses = []
                for item in all_items:
                    prompt = f"{STRICT_INLINE_HEADER}\n\n{item['prompt']}"
                    t0 = time.time()
                    try:
                        r = dispatch_fn(target, item, prompt)
                        if not isinstance(r, dict):
                            r = {"ok": True, "text": str(r), "latency_s": round(time.time() - t0, 3), "usage": {}}
                        else:
                            r.setdefault("ok", True)
                            r.setdefault("latency_s", round(time.time() - t0, 3))
                            r.setdefault("usage", {})
                        responses.append(r)
                    except Exception as exc:
                        responses.append({"ok": False, "text": "", "latency_s": round(time.time() - t0, 3), "usage": {}, "error": str(exc)})
            else:
                responses = _live_execute_target(target, all_items, max_concurrency=max_concurrency, timeout=timeout)
            repeat_batches.append(responses)

        entry = _aggregate_target(target, all_items, repeat_batches, categories)
        target_entries.append(entry)
        (out_path / f"{target['safe_id']}.json").write_text(
            json.dumps(entry, ensure_ascii=False, indent=2),
            encoding="utf-8",
            newline="\n",
        )

    summary: Dict[str, Any] = {
        "generated_at": datetime.now(CST).isoformat(timespec="seconds"),
        "dataset_name": dataset.get("name", "golden"),
        "dataset_version": dataset.get("version", "1.0"),
        "repeats": n_repeats,
        "tasks_count": sum(1 for it in all_items if it.get("category") != "negative_controls"),
        "neg_controls_count": sum(1 for it in all_items if it.get("category") == "negative_controls"),
        "categories": categories,
        "targets": target_entries,
    }
    report_md = render_report_markdown(summary)
    (out_path / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
        newline="\n",
    )
    (out_path / "CALIBRATION_REPORT.md").write_text(report_md, encoding="utf-8", newline="\n")
    return summary


def main() -> int:
    if __package__:
        from .env_loader import load_env
    else:
        from env_loader import load_env
    load_env()
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass

    parser = argparse.ArgumentParser(description="AIHub Objective Multi-Model Calibration Benchmark")
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET_PATH), help="Path to golden JSON dataset")
    parser.add_argument("--targets", default=DEFAULT_TARGETS, help="Comma-separated 'platform:model[@reasoning]'")
    parser.add_argument("--out-dir", default=str(BENCHMARKS_DIR / "latest"), help="Output directory")
    parser.add_argument("--max-concurrency", type=int, default=3, help="Max concurrent requests per target (1..3)")
    parser.add_argument("--timeout", type=int, default=180, help="Per-item timeout in seconds")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of items for smoke runs")
    parser.add_argument("--repeats", type=int, default=1, help="Number of independent repeats per item (default: 1)")
    parser.add_argument("--dry-run", action="store_true", help="Validate dataset/targets and exit")
    parser.add_argument("--report-only", action="store_true", help="Regenerate CALIBRATION_REPORT.md from existing summary.json")
    args = parser.parse_args()

    out_path = Path(args.out_dir)
    if args.report_only:
        sum_file = out_path / "summary.json"
        summary = json.loads(sum_file.read_text(encoding="utf-8-sig"))
        report_md = render_report_markdown(summary)
        (out_path / "CALIBRATION_REPORT.md").write_text(report_md, encoding="utf-8", newline="\n")
        print(f"Regenerated {out_path / 'CALIBRATION_REPORT.md'}")
        return 0

    dataset = load_dataset(args.dataset)
    targets = [parse_target(t) for t in args.targets.split(",") if t.strip()]
    tasks_cnt = len(dataset.get("tasks") or [])
    neg_cnt = len(dataset.get("negative_controls") or [])

    if args.dry_run:
        eval_cnt = min(tasks_cnt, max(0, args.limit)) + neg_cnt if args.limit is not None else (tasks_cnt + neg_cnt)
        print(
            json.dumps(
                {
                    "dry_run": True,
                    "dataset": str(args.dataset),
                    "dataset_name": dataset.get("name"),
                    "tasks": tasks_cnt,
                    "negative_controls": neg_cnt,
                    "selected_items": eval_cnt,
                    "repeats": max(1, int(args.repeats or 1)),
                    "total_calls_per_target": eval_cnt * max(1, int(args.repeats or 1)),
                    "categories": dataset.get("categories"),
                    "targets": targets,
                    "out_dir": str(out_path),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    summary = run_benchmark(
        dataset=dataset,
        targets=targets,
        out_dir=out_path,
        max_concurrency=args.max_concurrency,
        timeout=args.timeout,
        limit=args.limit,
        repeats=args.repeats,
    )
    print(f"Benchmark completed -> {out_path / 'CALIBRATION_REPORT.md'}")
    for entry in summary["targets"]:
        t = entry["target"]
        m = entry["metrics"]
        print(
            f"  - {t['spec']}: tasks={m['tasks_passed']}/{m['tasks_total']} "
            f"neg={m['neg_controls_passed']}/{m['neg_controls_total']} "
            f"json={m['json_compliance_rate']*100:.1f}% tokens={m['total_tokens']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
