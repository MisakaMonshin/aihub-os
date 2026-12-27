#!/usr/bin/env python3
"""Intra-platform parallel Squad & Team-Lead hierarchical verification engine for AIHub-OSS."""

from __future__ import annotations

import contextlib

import concurrent.futures
import json
import random
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

if __package__:
    from . import agent_hub, ledger, router, upstream_guard
else:
    import agent_hub
    import ledger
    import router
    import upstream_guard


_REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SQUAD_ARCHIVE_DIR = _REPO_ROOT / "academy" / "archive" / "squads"
_MAX_WORKERS_HARD_CAP = 8

PLATFORM_SQUAD_DEFAULTS: Dict[str, Dict[str, Any]] = {
    "xai": {
        "worker_model": "grok-3-mini",
        "lead_platform": "xai",
        "lead_model": "grok-3",
        "lead_fallbacks": [("xai", "grok-3-mini")],
        "default_concurrency": 4,
        "max_concurrency": 8,
    },
    "openai": {
        "worker_model": "gpt-4.1-mini",
        "lead_platform": "openai",
        "lead_model": "gpt-4.1",
        "lead_fallbacks": [("openai", "gpt-4.1-mini")],
        "default_concurrency": 4,
        "max_concurrency": 8,
    },
    "deepseek": {
        "worker_model": "deepseek-chat",
        "lead_platform": "deepseek",
        "lead_model": "deepseek-reasoner",
        "lead_fallbacks": [("deepseek", "deepseek-chat")],
        "default_concurrency": 4,
        "max_concurrency": 6,
    },
    "openrouter": {
        "worker_model": "openrouter/auto",
        "lead_platform": "openrouter",
        "lead_model": "openrouter/auto",
        "lead_fallbacks": [],
        "default_concurrency": 3,
        "max_concurrency": 6,
    },
    "ollama": {
        "worker_model": "llama3.2",
        "lead_platform": "ollama",
        "lead_model": "llama3.2",
        "lead_fallbacks": [],
        "default_concurrency": 2,
        "max_concurrency": 4,
    },
    "opencode": {
        "worker_model": "opencode/deepseek-v4.1-flash-free",
        "lead_platform": "opencode",
        "lead_model": "opencode/deepseek-v4.1-flash-free",
        "lead_fallbacks": [("opencode", "opencode/hy4-flash-free")],
        "default_concurrency": 3,
        "max_concurrency": 5,
    },
    "stepfun": {
        "worker_model": "step-3.7-flash",
        "lead_platform": "stepfun",
        "lead_model": "step-5",
        "lead_fallbacks": [("stepfun", "step-3.7-flash")],
        "default_concurrency": 4,
        "max_concurrency": 5,
    },
    "custom": {
        "worker_model": "default",
        "lead_platform": "custom",
        "lead_model": "default",
        "lead_fallbacks": [],
        "default_concurrency": 3,
        "max_concurrency": 6,
    },
}

SQUAD_PRESETS: Dict[str, List[Dict[str, str]]] = {
    "code_review": [
        {"name": "reviewer", "role": "reviewer", "focus": "Correctness, edge conditions, locking/concurrency, and contract bugs"},
        {"name": "test_writer", "role": "test_writer", "focus": "Missing regression tests, boundary inputs, and assertions"},
        {"name": "security_auditor", "role": "reviewer", "focus": "Input validation, SSRF/path traversal, error swallowing, and secret hygiene"},
    ],
    "feature_design": [
        {"name": "architect", "role": "architect", "focus": "Module decomposition, API contracts, and operational simplicity"},
        {"name": "implementer", "role": "implementer", "focus": "Minimal viable file-by-file plan and backward compatibility"},
        {"name": "edge_case_hunter", "role": "architect", "focus": "Failure paths, timeouts, retry backoff, and OS encoding limits"},
    ],
    "docs_and_qa": [
        {"name": "doc_writer", "role": "summarizer", "focus": "Documentation clarity, runnable examples, and API accuracy"},
        {"name": "test_writer", "role": "test_writer", "focus": "Verification commands and automated regression coverage"},
        {"name": "consistency_checker", "role": "reviewer", "focus": "Schema/flag consistency and stale docs detection"},
    ],
    "deep_audit": [
        {"name": "correctness", "role": "reviewer", "focus": "Core invariants and state-machine correctness"},
        {"name": "concurrency", "role": "reviewer", "focus": "Races, timeouts, cancellation, and resource cleanup"},
        {"name": "security", "role": "reviewer", "focus": "SSRF/traversal guards, auth handling, and credential redaction"},
        {"name": "performance", "role": "architect", "focus": "Latency hot paths, streaming TTFT, and I/O bottlenecks"},
        {"name": "tests", "role": "test_writer", "focus": "Missing test coverage and high-value negative tests"},
        {"name": "maintainability", "role": "architect", "focus": "Coupling, dead code, and minimal refactors"},
    ],
    "goldfish": [
        {"name": "diff_verifier", "role": "reviewer", "focus": "Zero-history blind review: verify actual diff/code strictly against acceptance criteria with exact file:line quotes; ignore prior claims"},
        {"name": "contract_auditor", "role": "reviewer", "focus": "Zero-history blind review: check interface contracts, parameter validation, defaults, and schema consistency"},
        {"name": "edge_breaker", "role": "reviewer", "focus": "Zero-history blind review: probe edge inputs, race conditions, failure paths, and missing regression tests"},
    ],
}

_VALID_VERDICTS = {"PASS", "NEEDS_PRINCIPAL_REVIEW", "BLOCKED"}


def _pack_worker_reports_for_lead(workers: Sequence[Dict[str, Any]], *, max_chars: int = 22000) -> str:
    total_budget = max(3000, int(max_chars))
    per_budget = max(600, (total_budget - 600) // max(1, len(workers)))
    sections: List[str] = []
    for w in workers:
        name = w.get("name") or f"worker-{w.get('index', 0) + 1}"
        header = f"### Worker `{name}` (role={w.get('role') or 'general'}, model={w.get('model')}, ok={w.get('ok')}, latency={w.get('latency_s')}s)"
        body = (w.get("text") or "").strip() if w.get("ok") else f"[FAILED] {w.get('error') or 'unknown error'}"
        if len(body) > per_budget:
            body = body[: per_budget - 24].rstrip() + "\n...[TRUNCATED]"
        sections.append(f"{header}\n{body}")
    return "\n\n".join(sections)


def _build_lead_prompt(*, platform: str, preset: str, task_prompt: str, packed_reports: str) -> str:
    return (
        f"You are the Team Lead reviewing parallel `{platform}` workers (preset=`{preset}`).\n"
        "Classify findings strictly into:\n"
        "1) `basic_approved`: grading suggestions for verified low-risk findings; no automatic code changes;\n"
        "2) `rejected_or_filtered`: ungrounded claims, duplicates, or hallucinations;\n"
        "3) `core_for_principal`: high-impact P0/P1 architectural or security issues requiring Principal review.\n"
        "Return a single JSON object with keys: verdict ('PASS'|'NEEDS_PRINCIPAL_REVIEW'|'BLOCKED'), "
        "summary (string), basic_approved (list[str]), rejected_or_filtered (list[str]), core_for_principal (list[{title,severity,evidence,recommendation}]).\n\n"
        f"ORIGINAL TASK:\n{task_prompt.strip()}\n\nWORKER REPORTS:\n{packed_reports}"
    )


def format_principal_brief_markdown(report: Dict[str, Any]) -> str:
    summary = report.get("squad_summary") or {}
    lead = report.get("lead_review") or {}
    workers = report.get("workers") or []
    lines = [
        f"# Squad Escalation Brief ({report.get('platform')} workers -> {lead.get('platform')}:{lead.get('model')} Lead)",
        "",
        f"- **Preset**: `{report.get('preset')}` | **Workers**: `{summary.get('succeeded', 0)}/{summary.get('total', 0)}` succeeded | **Wall**: `{summary.get('wall_seconds', 0)}s`",
        f"- **Lead Verdict**: **`{lead.get('verdict') or 'NEEDS_PRINCIPAL_REVIEW'}`** ({lead.get('latency_s', '-')}s)",
        "",
    ]
    if lead.get("summary"):
        lines.extend([f"> **Lead Summary**: {str(lead['summary']).strip()}", ""])
    lines.append("## Core Items for Principal Review")
    for item in lead.get("core_for_principal") or []:
        if isinstance(item, dict):
            lines.append(f"- **[{item.get('severity', 'P1')}] {item.get('title', 'Issue')}**: {item.get('evidence', '')} · {item.get('recommendation', '')}".strip())
        else:
            lines.append(f"- {item}")
    if not (lead.get("core_for_principal") or []):
        lines.append("- None")
    lines.extend(["", "## Grading suggestions (`basic_approved`; no automatic code changes)"])
    for item in lead.get("basic_approved") or []:
        lines.append(f"- {item}")
    if not (lead.get("basic_approved") or []):
        lines.append("- None")
    lines.extend(["", "## Rejected / Filtered"])
    for item in lead.get("rejected_or_filtered") or []:
        lines.append(f"- {item}")
    if not (lead.get("rejected_or_filtered") or []):
        lines.append("- None")
    lines.extend(["", "## Worker Metrics", "| Worker | Role | Model | OK | Latency | Tok/s |", "| --- | --- | --- | --- | ---: | ---: |"])
    for w in workers:
        tps = f"{w['tok_s']} tok/s" if w.get("tok_s") is not None else "—"
        lines.append(f"| {w.get('name')} | {w.get('role') or 'general'} | `{w.get('model')}` | {w.get('ok')} | {w.get('latency_s')}s | {tps} |")
    lines.append("")
    return "\n".join(lines)


def _normalize_worker_specs(
    *,
    prompt: str,
    eff_worker_model: str,
    preset: Optional[str],
    roles: Optional[Sequence[str]],
    jobs: Optional[Sequence[Union[str, Dict[str, Any]]]],
    context_files: Optional[Sequence[Any]],
) -> Tuple[str, List[Dict[str, Any]]]:
    specs: List[Dict[str, Any]] = []
    if jobs is not None:
        if not jobs:
            raise ValueError("'jobs' must not be empty when provided.")
        for idx, raw in enumerate(jobs):
            job = {"task": raw} if isinstance(raw, str) else dict(raw)
            task = str(job.get("task") or job.get("prompt") or prompt or "").strip()
            if not task:
                raise ValueError(f"Squad job #{idx} is missing 'task'/'prompt'")
            role = job.get("role")
            name = str(job.get("name") or (f"{role}-{idx + 1}" if role else f"worker-{idx + 1}")).strip()
            specs.append(
                {
                    "index": idx,
                    "name": name,
                    "role": role,
                    "task": task,
                    "context_files": job.get("context_files") if job.get("context_files") is not None else context_files,
                    "context_text": job.get("context_text"),
                    "output_format": job.get("output_format"),
                    "model": str(job.get("model") or eff_worker_model),
                }
            )
        return "custom_jobs", specs

    if not str(prompt or "").strip():
        raise ValueError("'prompt' is required when 'jobs' is not provided.")

    if roles is not None:
        role_list = [str(r).strip() for r in roles if str(r).strip()]
        if not role_list:
            raise ValueError("'roles' must contain at least one non-empty role.")
        for idx, r_name in enumerate(role_list):
            specs.append(
                {
                    "index": idx,
                    "name": r_name,
                    "role": r_name,
                    "task": f"{prompt.strip()}\n\n[Focus]: {r_name}",
                    "context_files": context_files,
                    "context_text": None,
                    "output_format": None,
                    "model": eff_worker_model,
                }
            )
        return "custom_roles", specs

    preset_key = str(preset or "code_review").strip().lower()
    if preset_key not in SQUAD_PRESETS:
        raise ValueError(f"Unknown squad preset '{preset}'. Choose from {sorted(SQUAD_PRESETS)}")
    for idx, entry in enumerate(SQUAD_PRESETS[preset_key]):
        specs.append(
            {
                "index": idx,
                "name": entry["name"],
                "role": entry["role"],
                "task": f"{prompt.strip()}\n\n[Focus]: {entry['focus']}",
                "context_files": context_files,
                "context_text": None,
                "output_format": None,
                "model": eff_worker_model,
            }
        )
    return preset_key, specs


def _write_squad_archive(report: Dict[str, Any], *, archive_dir: Optional[Union[str, Path]] = None) -> str:
    target_dir = Path(archive_dir) if archive_dir else DEFAULT_SQUAD_ARCHIVE_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S", time.localtime())
    stem = f"{ts}_{report.get('platform', 'squad')}_{report.get('preset', 'custom')}_{int(time.time_ns() % 100000):05d}"
    md_path = target_dir / f"{stem}.md"
    json_path = target_dir / f"{stem}.json"
    full_md = [report.get("principal_brief_markdown") or "", "", "## Raw Worker Outputs", ""]
    for w in report.get("workers") or []:
        full_md.append(f"### [{ 'OK' if w.get('ok') else 'FAIL' }] {w.get('name')} (`{w.get('model')}`)\n")
        full_md.append((w.get("text") or "").strip() if w.get("ok") else f"Error: {w.get('error')}\n")
    md_path.write_text("\n".join(full_md), encoding="utf-8", newline="\n")
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    return str(md_path)


def run_squad(
    prompt: str = "",
    *,
    platform: str = "xai",
    worker_model: Optional[str] = None,
    lead_platform: Optional[str] = None,
    lead_model: Optional[str] = None,
    preset: Optional[str] = None,
    roles: Optional[Sequence[str]] = None,
    jobs: Optional[Sequence[Union[str, Dict[str, Any]]]] = None,
    context_files: Optional[Sequence[Any]] = None,
    max_concurrency: Optional[int] = None,
    timeout: int = 180,
    max_lead_input_chars: int = 22000,
    archive: bool = False,
    archive_dir: Optional[Union[str, Path]] = None,
    caller: str = "cli",
    tag: Optional[str] = None,
    hub: Any = None,
    state_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    norm_plat = agent_hub.AgentHub._normalize_platform(platform)
    if norm_plat not in PLATFORM_SQUAD_DEFAULTS:
        raise ValueError(f"Unsupported squad platform '{platform}'. Choose from {sorted(PLATFORM_SQUAD_DEFAULTS)}")
    cfg = PLATFORM_SQUAD_DEFAULTS[norm_plat]
    eff_worker_model = str(worker_model or cfg["worker_model"])
    eff_lead_plat = agent_hub.AgentHub._normalize_platform(lead_platform or cfg["lead_platform"])
    eff_lead_model = str(lead_model or PLATFORM_SQUAD_DEFAULTS.get(eff_lead_plat, {}).get("lead_model") or agent_hub.AgentHub._recommended_model(eff_lead_plat) or "default")
    eff_conc = max(1, min(_MAX_WORKERS_HARD_CAP, int(cfg["max_concurrency"]), int(max_concurrency or cfg["default_concurrency"])))

    preset_used, specs = _normalize_worker_specs(
        prompt=prompt,
        eff_worker_model=eff_worker_model,
        preset=preset,
        roles=roles,
        jobs=jobs,
        context_files=context_files,
    )
    # Validate the entire batch before submitting even the first worker.
    for spec in specs:
        upstream_guard.assert_privacy_clean(spec["name"])
        built = agent_hub.build_worker_prompt(
            task=spec["task"],
            role=spec["role"],
            context_files=spec.get("context_files"),
            context_text=spec.get("context_text"),
            inline_only=True,
            output_format=spec.get("output_format"),
        )
        # Bound outbound worker input before privacy scanning (24k characters).
        built = built[:24000]
        upstream_guard.assert_privacy_clean(built)
        spec["built"] = built
    if hub is None:
        hub = agent_hub.AgentHub()

    t_start = time.time()
    workers_results: List[Optional[Dict[str, Any]]] = [None] * len(specs)

    def _run_worker(spec: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        idx = spec["index"]
        t0 = time.time()
        try:
            out = router._guarded_dispatch(hub, is_probe=False,
                platform=norm_plat,
                prompt=spec["built"],
                model=spec["model"],
                inline_only=False,
                timeout=timeout,
                return_usage=True,
            )
            lat_s = round(time.time() - t0, 3)
            parsed = router._extract_dispatch_payload(out, norm_plat, spec["model"], latency_s=lat_s)
            try:
                ledger.record_call(
                    caller=caller,
                    tier="squad_worker",
                    platform=norm_plat,
                    model=parsed["actual_model"],
                    ok=True,
                    latency_s=lat_s,
                    ttft_ms=parsed["ttft_ms"],
                    tok_s=parsed["tok_s"],
                    e2e_tok_s=parsed["e2e_tok_s"],
                    prompt_chars=len(spec["built"]),
                    response_chars=len(parsed["response"]),
                    input_tokens=parsed["input_tokens"],
                    output_tokens=parsed["output_tokens"],
                    cost_credits=parsed["cost_credits"],
                    credits_source=parsed["credits_source"],
                    tag=tag or f"squad:{norm_plat}:worker:{spec['name']}",
                    state_dir=state_dir,
                )
            except OSError:
                pass
            return idx, {
                "index": idx,
                "name": spec["name"],
                "role": spec["role"],
                "platform": norm_plat,
                "model": parsed["actual_model"],
                "ok": True,
                "text": parsed["response"],
                "parsed_json": agent_hub.extract_json_block(parsed["response"]),
                "usage": parsed["usage"],
                "latency_s": lat_s,
                "ttft_ms": parsed["ttft_ms"],
                "tok_s": parsed["tok_s"],
                "e2e_tok_s": parsed["e2e_tok_s"],
                "error": None,
            }
        except upstream_guard.PrivacyPreflightError:
            raise
        except Exception as exc:
            ledger.record_call(caller=caller, tier="squad_worker", platform=norm_plat, model=spec["model"], ok=False, error=upstream_guard.redact_sensitive(str(exc)), state_dir=state_dir)
            return idx, {
                "index": idx,
                "name": spec["name"],
                "role": spec["role"],
                "platform": norm_plat,
                "model": spec["model"],
                "ok": False,
                "text": "",
                "parsed_json": None,
                "usage": {},
                "latency_s": round(time.time() - t0, 3),
                "ttft_ms": None,
                "tok_s": None,
                "e2e_tok_s": None,
                "error": str(exc),
            }

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(eff_conc, len(specs)))) as pool:
        futs = {pool.submit(_run_worker, sp): sp for sp in specs}
        for fut in concurrent.futures.as_completed(futs):
            sp = futs[fut]
            try:
                idx, item = fut.result()
            except upstream_guard.PrivacyPreflightError:
                raise
            except Exception as exc:
                idx = sp["index"]
                item = {
                    "index": idx,
                    "name": sp["name"],
                    "role": sp["role"],
                    "platform": norm_plat,
                    "model": sp["model"],
                    "ok": False,
                    "text": "",
                    "latency_s": 0.0,
                    "error": str(exc),
                }
            workers_results[idx] = item

    workers_out = [w for w in workers_results if w is not None]
    succeeded = sum(1 for w in workers_out if w.get("ok"))

    if succeeded == 0:
        lead_review: Dict[str, Any] = {
            "ok": False,
            "platform": eff_lead_plat,
            "model": eff_lead_model,
            "verdict": "BLOCKED",
            "summary": "All squad workers failed.",
            "basic_approved": [],
            "rejected_or_filtered": [],
            "core_for_principal": [{"title": "All workers failed", "severity": "P0", "evidence": "; ".join(str(w.get("error")) for w in workers_out)[:400], "recommendation": "Check provider credentials and --status."}],
            "parsed": False,
            "fallback_from": [],
            "latency_s": 0.0,
        }
    else:
        packed_reports = _pack_worker_reports_for_lead(workers_out, max_chars=max_lead_input_chars)
        lead_prompt = _build_lead_prompt(platform=norm_plat, preset=preset_used, task_prompt=prompt or "Review tasks", packed_reports=packed_reports)
        lead_prompt = lead_prompt[:max(1, int(max_lead_input_chars))]
        upstream_guard.assert_privacy_clean(lead_prompt)
        candidates = [(eff_lead_plat, eff_lead_model)] + (list(cfg.get("lead_fallbacks") or []) if lead_platform is None and lead_model is None else [])
        lead_fallback_from: List[str] = []
        lead_parsed: Optional[Dict[str, Any]] = None
        used_plat, used_model, lead_lat, lead_err = eff_lead_plat, eff_lead_model, 0.0, None
        for lp, lm in candidates:
            t_lead = time.time()
            try:
                raw_lead = router._guarded_dispatch(hub, is_probe=False,platform=lp, prompt=lead_prompt, model=lm, inline_only=False, timeout=timeout, return_usage=True)
                lead_lat = round(time.time() - t_lead, 3)
                lead_parsed = router._extract_dispatch_payload(raw_lead, lp, lm, latency_s=lead_lat)
                used_plat, used_model = lp, lead_parsed["actual_model"]
                break
            except upstream_guard.PrivacyPreflightError:
                raise
            except Exception as exc:
                lead_lat = round(time.time() - t_lead, 3)
                lead_fallback_from.append(f"{lp}:{lm}")
                lead_err = upstream_guard.redact_sensitive(str(exc))
                with contextlib.suppress(Exception):
                    ledger.record_call(
                        caller=caller,
                        tier="squad_lead",
                        platform=lp,
                        model=lm,
                        ok=False,
                        latency_s=lead_lat,
                        error=lead_err,
                        state_dir=state_dir,
                    )

        if lead_parsed is not None:
            parsed_json = agent_hub.extract_json_block(lead_parsed["response"])
            if isinstance(parsed_json, dict):
                v = str(parsed_json.get("verdict") or "NEEDS_PRINCIPAL_REVIEW").upper()
                lead_review = {
                    "ok": True,
                    "platform": used_plat,
                    "model": used_model,
                    "verdict": v if v in _VALID_VERDICTS else "NEEDS_PRINCIPAL_REVIEW",
                    "summary": str(parsed_json.get("summary") or "").strip(),
                    "basic_approved": parsed_json.get("basic_approved") or [],
                    "rejected_or_filtered": parsed_json.get("rejected_or_filtered") or [],
                    "core_for_principal": parsed_json.get("core_for_principal") or [],
                    "parsed": True,
                    "fallback_from": lead_fallback_from,
                    "latency_s": lead_lat,
                }
            else:
                lead_review = {
                    "ok": True,
                    "platform": used_plat,
                    "model": used_model,
                    "verdict": "NEEDS_PRINCIPAL_REVIEW",
                    "summary": lead_parsed["response"][:800],
                    "basic_approved": [],
                    "rejected_or_filtered": [],
                    "core_for_principal": [{"title": "Unstructured Lead Report", "severity": "P1", "evidence": lead_parsed["response"][:800], "recommendation": "Review raw output."}],
                    "parsed": False,
                    "fallback_from": lead_fallback_from,
                    "latency_s": lead_lat,
                }
        else:
            lead_review = {
                "ok": False,
                "platform": used_plat,
                "model": used_model,
                "verdict": "BLOCKED",
                "summary": f"Team lead failed: {lead_err}",
                "basic_approved": [],
                "rejected_or_filtered": [],
                "core_for_principal": [{"title": "Team lead failure", "severity": "P0", "evidence": str(lead_err), "recommendation": "Inspect worker outputs directly."}],
                "parsed": False,
                "fallback_from": lead_fallback_from,
                "latency_s": lead_lat,
            }

    report: Dict[str, Any] = {
        "ok": succeeded > 0 and bool(lead_review.get("ok")),
        "platform": norm_plat,
        "preset": preset_used,
        "worker_model": eff_worker_model,
        "lead_platform": lead_review.get("platform"),
        "lead_model": lead_review.get("model"),
        "squad_summary": {
            "platform": norm_plat,
            "preset": preset_used,
            "total": len(workers_out),
            "succeeded": succeeded,
            "failed": len(workers_out) - succeeded,
            "max_concurrency": eff_conc,
            "wall_seconds": round(time.time() - t_start, 2),
            "lead_verdict": lead_review.get("verdict"),
        },
        "workers": workers_out,
        "lead_review": lead_review,
    }
    report["principal_brief_markdown"] = format_principal_brief_markdown(report)
    if archive:
        report["archive_path"] = _write_squad_archive(report, archive_dir=archive_dir)
    return report
