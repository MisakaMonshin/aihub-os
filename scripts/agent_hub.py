#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AIHub-OSS Unified Multi-Provider Dispatcher & CLI (v2.5.1)
=================================================
Zero-dependency Python 3.12 router and orchestrator across:
- xAI Grok (`xai`)
- OpenAI (`openai`)
- DeepSeek (`deepseek`)
- OpenRouter (`openrouter`)
- Local Ollama (`ollama`)
- StepFun (`stepfun`)
- OpenCode Headless CLI (`opencode`)
- Custom OpenAI-compatible endpoints (`custom`)
"""

from __future__ import annotations

import argparse
import concurrent.futures
import itertools
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(BASE_DIR)

__version__ = "2.5.1"

ROLE_PRESETS: Dict[str, str] = {
    "reviewer": (
        "You are a senior code & correctness reviewer. Focus strictly on concrete bugs, "
        "boundary conditions, contract mismatches, silent failure modes, and dead/misleading code. "
        "Cite exact line numbers from the provided snippets."
    ),
    "math_auditor": (
        "You are a statistical & ML rigor auditor. Verify equations, probabilistic assumptions, "
        "normalization, numerical stability, label leakage, and optimization logic. "
        "Cite exact line numbers and concrete counterexamples."
    ),
    "architect": (
        "You are a systems & interface architect. Evaluate modularity, coupling, failure isolation, "
        "concurrency/latency bottlenecks, and minimal high-leverage refactors."
    ),
    "test_writer": (
        "You are a test engineer. Propose concise, self-contained unittest/pytest unit tests covering "
        "both nominal paths and sharp edge/regression cases for the provided code."
    ),
    "research_critic": (
        "You are an experimental methodology reviewer. Audit baselines, ablations, fairness of comparisons, "
        "seed/reproducibility controls, and threats to validity."
    ),
    "summarizer": (
        "You are a technical brief writer. Distill the provided material into crisp, accurate, "
        "non-redundant takeaways grounded strictly in the provided text."
    ),
}

INLINE_ONLY_RULE = (
    "EXECUTION RULE (INLINE-ONLY): All required code and context are provided directly below. "
    "Do NOT attempt to invoke tools, open files, or run commands before answering. "
    "Produce your full concrete analysis directly, citing exact line numbers from the snippets."
)

MODEL_MATRIX: Dict[str, List[Dict[str, Any]]] = {
    "free_and_local": [
        {"platform": "opencode", "model": "opencode/deepseek-v4.1-flash-free", "cost_note": "Free headless CLI"},
        {"platform": "opencode", "model": "opencode/hy4-flash-free", "cost_note": "Free headless CLI fallback"},
        {"platform": "ollama", "model": "llama3.2", "cost_note": "Local OpenAI-compatible runtime ($0 API cost)"},
    ],
    "flash_and_pro": [
        {"platform": "xai", "model": "grok-3-mini", "cost_note": "xAI fast reasoning & coding"},
        {"platform": "openai", "model": "gpt-4.1-mini", "cost_note": "OpenAI balanced coding & multimodal"},
        {"platform": "deepseek", "model": "deepseek-chat", "cost_note": "DeepSeek general coding & synthesis"},
        {"platform": "stepfun", "model": "step-5", "cost_note": "StepFun Step-5 (1M ctx)"},
        {"platform": "openrouter", "model": "openrouter/auto", "cost_note": "OpenRouter unified aggregator"},
    ],
    "flagship": [
        {"platform": "xai", "model": "grok-3", "cost_note": "xAI flagship reasoning & engineering"},
        {"platform": "openai", "model": "gpt-4.1", "cost_note": "OpenAI flagship generalist"},
        {"platform": "deepseek", "model": "deepseek-reasoner", "cost_note": "DeepSeek deep reasoning flagship"},
    ],
}


def parse_file_spec(spec: Union[str, Tuple[str, Optional[int], Optional[int]], Dict[str, Any]]) -> Tuple[str, Optional[int], Optional[int]]:
    if isinstance(spec, dict):
        return (
            str(spec["path"]),
            int(spec["start"]) if spec.get("start") is not None else None,
            int(spec["end"]) if spec.get("end") is not None else None,
        )
    if isinstance(spec, (tuple, list)):
        path = str(spec[0])
        start = int(spec[1]) if len(spec) > 1 and spec[1] is not None else None
        end = int(spec[2]) if len(spec) > 2 and spec[2] is not None else None
        return path, start, end
    text = str(spec).strip()
    m = re.match(r"^(.*?):(\d+)(?:-(\d+))?$", text)
    if m:
        return m.group(1), int(m.group(2)), (int(m.group(3)) if m.group(3) else int(m.group(2)))
    return text, None, None


def _resolve_context_path(raw_path: str, base_dir: Optional[str] = None) -> Path:
    root = Path(base_dir or Path.cwd()).resolve()
    candidate = (root / raw_path).resolve()
    if not candidate.is_relative_to(root):
        raise PermissionError("Context path escapes root")
    return candidate


def pack_context_files(
    file_specs: Sequence[Union[str, Tuple[str, Optional[int], Optional[int]], Dict[str, Any]]],
    base_dir: Optional[str] = None,
    max_total_chars: int = 60000,
) -> str:
    """Read requested file slices with 1-based line numbers for zero-tool worker prompts."""
    if not file_specs:
        return ""
    blocks: List[str] = []
    remaining = max_total_chars
    for spec in file_specs:
        raw_path, start, end = parse_file_spec(spec)
        resolved = _resolve_context_path(raw_path, base_dir=base_dir)
        if not resolved.exists() or not resolved.is_file():
            blocks.append(f"[FILE MISSING: {raw_path}]")
            continue
        lines = resolved.read_text(encoding="utf-8", errors="replace").splitlines()
        total = len(lines)
        s_idx = max(1, int(start) if start is not None else 1)
        e_idx = total if end is None else min(total, max(int(end), 0))
        if s_idx > e_idx:
            blocks.append(f"[FILE {resolved.name} (empty range {s_idx}-{e_idx} of {total})]")
            continue
        numbered = [f"{ln}: {lines[ln - 1]}" for ln in range(s_idx, e_idx + 1)]
        header = f"[FILE {resolved.name} (lines {s_idx}-{e_idx} of {total})]"
        body = "\n".join(numbered)
        max_ticks = max((len(m.group(0)) for m in re.finditer(r"`+", body)), default=3)
        fence = "`" * max(4, max_ticks + 1)
        section = f"{header}\n{fence}\n{body}\n{fence}"
        if len(section) > remaining:
            overhead = len(header) + len(fence) * 2 + 24
            if remaining <= overhead + 16:
                blocks.append("[CONTEXT BUDGET EXHAUSTED]")
                break
            budget = remaining - overhead
            kept: List[str] = []
            used = 0
            for ln_str in numbered:
                add_len = len(ln_str) + (1 if kept else 0)
                if used + add_len > budget:
                    break
                kept.append(ln_str)
                used += add_len
            partial_body = "\n".join(kept) if kept else numbered[0][:budget]
            blocks.append(f"{header}\n{fence}\n{partial_body}\n[TRUNCATED]\n{fence}")
            break
        blocks.append(section)
        remaining -= len(section) + 2
    return "\n\n".join(blocks)


def _usage_tokens(usage: Any) -> Tuple[int, int, int]:
    u = usage if isinstance(usage, dict) else {}
    in_tok = int(u.get("inputTokens") or u.get("input_tokens") or u.get("prompt_tokens") or u.get("input") or 0)
    out_tok = int(u.get("outputTokens") or u.get("output_tokens") or u.get("completion_tokens") or u.get("output") or 0)
    tot_tok = int(u.get("totalTokens") or u.get("total_tokens") or u.get("total") or 0)
    return in_tok, out_tok, tot_tok or (in_tok + out_tok)


def build_worker_prompt(
    task: str,
    role: Optional[str] = None,
    context_files: Optional[Sequence[Union[str, Tuple[str, Optional[int], Optional[int]], Dict[str, Any]]]] = None,
    context_text: Optional[str] = None,
    inline_only: bool = True,
    subagent_parallel: bool = False,
    output_format: Optional[str] = None,
    base_dir: Optional[str] = None,
    max_context_chars: int = 60000,
) -> str:
    parts: List[str] = []
    if role:
        role_key = role.strip().lower()
        parts.append(f"ROLE ({role}):\n{ROLE_PRESETS.get(role_key, role.strip())}")
    if inline_only:
        parts.append(INLINE_ONLY_RULE)
    parts.append(f"TASK:\n{task.strip()}")
    if output_format:
        fmt = output_format.strip().lower()
        if fmt == "json":
            parts.append("OUTPUT FORMAT:\nReturn valid JSON only (or a single ```json``` block).")
        elif fmt == "bullets":
            parts.append("OUTPUT FORMAT:\nUse concise bullet points ordered by severity. Cite exact line numbers.")
        elif fmt == "markdown":
            parts.append("OUTPUT FORMAT:\nUse concise Markdown headings and bullet points.")
        else:
            parts.append(f"OUTPUT FORMAT:\n{output_format.strip()}")
    packed_chars = 0
    if context_files:
        packed = pack_context_files(context_files, base_dir=base_dir, max_total_chars=max_context_chars)
        if packed:
            parts.append(f"CONTEXT FILES:\n{packed}")
            packed_chars = len(packed)
    if context_text and context_text.strip():
        ctx = context_text.strip()
        ctx_budget = max(0, max_context_chars - packed_chars)
        if len(ctx) > ctx_budget:
            ctx = "[CONTEXT TEXT EXHAUSTED]" if ctx_budget <= 40 else (ctx[: ctx_budget - 28].rstrip() + "\n[CONTEXT TEXT TRUNCATED]")
        parts.append(f"ADDITIONAL CONTEXT:\n{ctx}")
    return "\n\n".join(parts)


def extract_json_block(text: str) -> Optional[Any]:
    if not text:
        return None
    for block in re.findall(r"```(?:json)?\s*([\s\S]*?)```", text, flags=re.IGNORECASE):
        try:
            return json.loads(block.strip())
        except Exception:
            continue
    try:
        return json.loads(text.strip())
    except Exception:
        return None


def active_crew_specs(specs: Sequence[str], *, now: Any = None) -> List[str]:
    if __package__:
        from . import router
    else:
        import router

    kept: List[str] = []
    for raw in specs:
        s = str(raw).strip()
        if not s:
            continue
        plat, sep, mod = s.partition(":")
        plat_norm = AgentHub._normalize_platform(plat)
        eff_mod = mod.strip() if (sep and mod.strip()) else AgentHub._recommended_model(plat_norm)
        if eff_mod and router.is_promo_expired(plat_norm, eff_mod, now):
            continue
        kept.append(s)
    return kept


class AgentHub:
    """Unified multi-provider dispatcher."""

    def __init__(self) -> None:
        self.available_platforms: Dict[str, Any] = {
            "xai": lambda **kw: self._dispatch_compat("xai", **kw),
            "openai": lambda **kw: self._dispatch_compat("openai", **kw),
            "deepseek": lambda **kw: self._dispatch_compat("deepseek", **kw),
            "openrouter": lambda **kw: self._dispatch_compat("openrouter", **kw),
            "ollama": lambda **kw: self._dispatch_compat("ollama", **kw),
            "custom": lambda **kw: self._dispatch_compat("custom", **kw),
            "opencode": self._dispatch_opencode,
            "stepfun": lambda **kw: self._dispatch_compat("stepfun", **kw),
        }

    @staticmethod
    def _normalize_platform(platform: str) -> str:
        raw = str(platform or "xai").strip().lower().replace("-", "_")
        aliases = {"grok": "xai", "x.ai": "xai", "local": "ollama", "step": "stepfun"}
        return aliases.get(raw, raw)

    @staticmethod
    def _recommended_model(platform: str) -> Optional[str]:
        return {
            "xai": "grok-3-mini",
            "openai": "gpt-4.1-mini",
            "deepseek": "deepseek-chat",
            "openrouter": "openrouter/auto",
            "ollama": "llama3.2",
            "opencode": "opencode/deepseek-v4.1-flash-free",
            "stepfun": "step-5",
            "custom": "default",
        }.get(AgentHub._normalize_platform(platform))

    def _dispatch_compat(self, provider: str, prompt: str, model: Optional[str] = None, **kwargs: Any) -> Any:
        if __package__:
            from . import openai_compat_bridge
        else:
            import openai_compat_bridge

        return openai_compat_bridge.query(
            prompt=prompt,
            model=model,
            provider=provider,
            timeout=kwargs.get("timeout", 120),
            as_dict=bool(kwargs.get("return_usage", False) or kwargs.get("as_dict", False)),
            messages=kwargs.get("messages"),
        )

    def _dispatch_opencode(self, prompt: str, model: Optional[str] = None, **kwargs: Any) -> Any:
        if __package__:
            from . import opencode_bridge
        else:
            import opencode_bridge

        res = opencode_bridge.query(
            prompt=prompt,
            model=model or opencode_bridge.DEFAULT_MODEL,
            cwd=kwargs.get("cwd"),
            timeout=kwargs.get("timeout", 120),
        )
        if bool(kwargs.get("return_usage", False) or kwargs.get("as_dict", False)):
            return {
                "result": res.get("response", ""),
                "response": res.get("response", ""),
                "platform": "opencode",
                "model": res.get("model"),
                "usage": res.get("tokens") or {},
                "cost": res.get("cost"),
                "elapsed_sec": res.get("elapsed_sec"),
                "latency_s": res.get("elapsed_sec"),
                "ttft_ms": res.get("ttft_ms"),
                "gen_s": res.get("gen_s"),
                "tok_s": res.get("tok_s"),
                "e2e_tok_s": res.get("e2e_tok_s"),
                "tok_estimated": res.get("tok_estimated", False),
            }
        return res.get("response", "")

    def dispatch(
        self,
        platform: str,
        prompt: str,
        model: Optional[str] = None,
        allow_paid: bool = True,
        role: Optional[str] = None,
        context_files: Optional[Sequence[Any]] = None,
        context_text: Optional[str] = None,
        inline_only: Optional[bool] = True,
        output_format: Optional[str] = None,
        **kwargs: Any,
    ) -> Any:
        norm = self._normalize_platform(platform)
        if norm not in self.available_platforms:
            raise ValueError(f"Unknown platform '{platform}'. Choose from {sorted(self.available_platforms)}")
        if not allow_paid and is_paid_route(norm, model or self._recommended_model(norm)):
            raise ValueError(f"Paid platform {norm!r} refused: allow_paid=False")
        effective_inline = bool(inline_only) if inline_only is not None else True
        if role or context_files or context_text or output_format or effective_inline:
            prompt = build_worker_prompt(
                task=prompt,
                role=role,
                context_files=context_files,
                context_text=context_text,
                inline_only=effective_inline,
                output_format=output_format,
                base_dir=kwargs.get("cwd"),
            )
        messages = kwargs.pop("messages", None)
        if messages:
            if norm == "opencode":
                # OpenCode CLI accepts one plain-text prompt; keep role labels in that text.
                prompt = "\n\n".join(f"[{m.get('role', 'user')}]\n{m.get('content', '')}" for m in messages)
            else:
                kwargs["messages"] = messages
        handler = self.available_platforms[norm]
        return handler(prompt=prompt, model=model, **kwargs) if model else handler(prompt=prompt, **kwargs)

    def _guarded_crew_dispatch(self, **kwargs):
        """Final outbound crew prompt through shared privacy + guard + failure ledger."""
        if __package__:
            from . import router
        else:
            import router
        platform = kwargs.pop("platform")
        model = kwargs.pop("model", None)
        prompt = str(kwargs.pop("prompt") or "")
        state_dir = kwargs.pop("state_dir", None)
        for k in ("role", "context_files", "context_text", "output_format"):
            kwargs.pop(k, None)
        kwargs.pop("inline_only", None)
        return router.guarded_call(
            platform,
            model,
            prompt,
            lambda: self.dispatch(platform=platform, prompt=prompt, model=model, inline_only=False, **kwargs),
            caller="crew",
            state_dir=state_dir,
            record_success=True,
        )

    def dispatch_batch(
        self,
        prompts: List[str],
        platform: str = "xai",
        model: Optional[str] = None,
        reasoning_level: str = "high",
        max_concurrency: int = 4,
        timeout: int = 180,
        cwd: Optional[str] = None,
        models: Optional[List[str]] = None,
        fail_fast: bool = False,
        **kwargs: Any,
    ) -> List[Dict[str, Any]]:
        norm = self._normalize_platform(platform)
        resolved = model or self._recommended_model(norm)
        if norm in ("xai", "openai", "deepseek", "openrouter", "stepfun", "ollama", "custom"):
            if __package__:
                from . import openai_compat_bridge
            else:
                import openai_compat_bridge

            return openai_compat_bridge.batch_query(
                prompts=prompts,
                provider=norm,
                model=resolved,
                max_concurrency=max_concurrency,
                timeout=timeout,
                models=models,
                fail_fast=fail_fast,
            )
        raise NotImplementedError(f"Batch execution is not implemented for platform='{norm}'")

    def dispatch_crew(
        self,
        jobs: Sequence[Union[str, Dict[str, Any]]],
        platform: str = "xai",
        default_model: Optional[str] = None,
        default_reasoning: str = "high",
        max_concurrency: int = 4,
        timeout: int = 180,
        allow_paid: bool = True,
        inline_only: Optional[bool] = True,
        save_path: Optional[str] = None,
        cwd: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not jobs:
            return {"crew_summary": {"platform": platform, "total": 0, "succeeded": 0, "failed": 0}, "workers": []}
        norm = self._normalize_platform(platform)
        if any(isinstance(j, dict) and j.get("platform") for j in jobs):
            return self.dispatch_multi_crew(
                jobs=jobs,
                default_platform=norm,
                default_reasoning=default_reasoning,
                max_concurrency=max_concurrency,
                timeout=timeout,
                inline_only=inline_only,
                save_path=save_path,
                cwd=cwd,
            )

        t_start = time.time()
        eff_default_model = default_model or self._recommended_model(norm)
        workers_count = max(1, min(8, int(max_concurrency or 4), len(jobs)))
        slots: List[Optional[Dict[str, Any]]] = [None] * len(jobs)

        def _run_one(idx: int, raw: Union[str, Dict[str, Any]]) -> Tuple[int, Dict[str, Any]]:
            job = {"task": raw} if isinstance(raw, str) else dict(raw)
            task = str(job.get("task") or job.get("prompt") or "").strip()
            if not task:
                raise ValueError(f"Crew job #{idx} is missing 'task'/'prompt'")
            name = str(job.get("name") or f"worker-{idx + 1}")
            role = job.get("role")
            mod = job.get("model") or eff_default_model
            built = build_worker_prompt(
                task=task,
                role=role,
                context_files=job.get("context_files"),
                context_text=job.get("context_text"),
                inline_only=bool(inline_only if job.get("inline_only") is None else job["inline_only"]),
                output_format=job.get("output_format"),
                base_dir=cwd,
            )
            t0 = time.time()
            try:
                out = self._guarded_crew_dispatch(
                    platform=norm,
                    prompt=built,
                    model=mod,
                    inline_only=False,
                    timeout=timeout,
                    cwd=cwd,
                    return_usage=True,
                )
                lat_s = round(time.time() - t0, 3)
                if __package__:
                    from . import ledger as _ledger
                else:
                    import ledger as _ledger

                text = str(out.get("result") or out.get("response") or "") if isinstance(out, dict) else str(out)
                usage = (out.get("usage") or {}) if isinstance(out, dict) else {}
                _, out_tok_u, _ = _usage_tokens(usage)
                spd = _ledger.compute_speed_metrics(output_tokens=out_tok_u, text=text, latency_s=lat_s)
                return idx, {
                    "index": idx,
                    "name": name,
                    "role": role,
                    "model": (out.get("model") if isinstance(out, dict) else None) or mod,
                    "ok": True,
                    "text": text,
                    "parsed_json": extract_json_block(text),
                    "usage": usage,
                    "latency_s": lat_s,
                    "ttft_ms": out.get("ttft_ms", spd["ttft_ms"]) if isinstance(out, dict) else spd["ttft_ms"],
                    "tok_s": out.get("tok_s", spd["tok_s"]) if isinstance(out, dict) else spd["tok_s"],
                    "e2e_tok_s": out.get("e2e_tok_s", spd["e2e_tok_s"]) if isinstance(out, dict) else spd["e2e_tok_s"],
                    "error": None,
                }
            except Exception as exc:
                return idx, {
                    "index": idx,
                    "name": name,
                    "role": role,
                    "model": mod,
                    "ok": False,
                    "text": "",
                    "parsed_json": None,
                    "usage": {},
                    "latency_s": round(time.time() - t0, 3),
                    "error": str(exc),
                }

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers_count) as pool:
            futs = [pool.submit(_run_one, i, j) for i, j in enumerate(jobs)]
            for fut in concurrent.futures.as_completed(futs):
                idx, item = fut.result()
                slots[idx] = item

        workers_out = [w for w in slots if w is not None]
        succeeded = sum(1 for w in workers_out if w.get("ok"))
        return {
            "crew_summary": {
                "platform": norm,
                "total": len(workers_out),
                "succeeded": succeeded,
                "failed": len(workers_out) - succeeded,
                "wall_seconds": round(time.time() - t_start, 2),
                "max_concurrency": workers_count,
            },
            "workers": workers_out,
        }

    def dispatch_multi_crew(
        self,
        jobs: Sequence[Union[str, Dict[str, Any]]],
        default_platform: str = "xai",
        default_reasoning: str = "high",
        max_concurrency: int = 4,
        timeout: int = 180,
        allow_paid: bool = True,
        inline_only: Optional[bool] = True,
        save_path: Optional[str] = None,
        cwd: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not jobs:
            return {"crew_summary": {"platform": "multi", "total": 0, "succeeded": 0, "failed": 0}, "workers": []}
        t_start = time.time()
        workers_count = max(1, min(8, int(max_concurrency or 4), len(jobs)))
        slots: List[Optional[Dict[str, Any]]] = [None] * len(jobs)

        def _run_job(idx: int, raw: Union[str, Dict[str, Any]]) -> Tuple[int, Dict[str, Any]]:
            job = {"task": raw} if isinstance(raw, str) else dict(raw)
            plat = self._normalize_platform(str(job.get("platform") or default_platform))
            mod = job.get("model") or self._recommended_model(plat)
            name = str(job.get("name") or f"{plat}:{mod}")
            task = str(job.get("task") or job.get("prompt") or "").strip()
            built = build_worker_prompt(
                task=task,
                role=job.get("role"),
                context_files=job.get("context_files"),
                context_text=job.get("context_text"),
                inline_only=bool(inline_only if job.get("inline_only") is None else job["inline_only"]),
                output_format=job.get("output_format"),
                base_dir=cwd,
            )
            t0 = time.time()
            try:
                out = self._guarded_crew_dispatch(
                    platform=plat,
                    prompt=built,
                    model=mod,
                    timeout=timeout,
                    cwd=cwd,
                    return_usage=True,
                )
                text = str(out.get("result") or out.get("response") or "") if isinstance(out, dict) else str(out)
                return idx, {
                    "index": idx,
                    "name": name,
                    "platform": plat,
                    "model": (out.get("model") if isinstance(out, dict) else None) or mod,
                    "ok": True,
                    "text": text,
                    "latency_s": round(time.time() - t0, 3),
                    "ttft_ms": out.get("ttft_ms") if isinstance(out, dict) else None,
                    "tok_s": out.get("tok_s") if isinstance(out, dict) else None,
                    "error": None,
                }
            except Exception as exc:
                return idx, {
                    "index": idx,
                    "name": name,
                    "platform": plat,
                    "model": mod,
                    "ok": False,
                    "text": "",
                    "latency_s": round(time.time() - t0, 3),
                    "error": str(exc),
                }

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers_count) as pool:
            futs = [pool.submit(_run_job, i, j) for i, j in enumerate(jobs)]
            for fut in concurrent.futures.as_completed(futs):
                idx, item = fut.result()
                slots[idx] = item

        workers_out = [w for w in slots if w is not None]
        succeeded = sum(1 for w in workers_out if w.get("ok"))
        return {
            "crew_summary": {
                "platform": "multi",
                "total": len(workers_out),
                "succeeded": succeeded,
                "failed": len(workers_out) - succeeded,
                "wall_seconds": round(time.time() - t_start, 2),
                "max_concurrency": workers_count,
            },
            "workers": workers_out,
        }

    def status(self, offline: bool = True) -> Dict[str, Any]:
        if __package__:
            from . import openai_compat_bridge, opencode_bridge
        else:
            import openai_compat_bridge
            import opencode_bridge

        res: Dict[str, Any] = {}
        for prov in ("xai", "openai", "deepseek", "openrouter", "stepfun", "ollama", "custom"):
            res[prov] = openai_compat_bridge.check_status(prov, offline=offline)
        res["opencode"] = opencode_bridge.check_status(offline=offline)
        res["_model_matrix"] = MODEL_MATRIX
        return res


def main() -> int:
    if __package__:
        from .env_loader import load_env
    else:
        from env_loader import load_env
    load_env()
    parser = argparse.ArgumentParser(description="AIHub-OSS Multi-Provider Semantic Router & Multi-Agent CLI")
    parser.add_argument("--version", action="version", version=f"aihub {__version__}")
    parser.add_argument("--status", action="store_true", help="Show provider readiness and model matrix")
    parser.add_argument("--offline", action="store_true", help="Check status offline without live API requests")
    parser.add_argument("--tier", choices=["free", "flash", "pro", "flagship", "0x", "fast", "main", "hard"], default=None)
    parser.add_argument("--platform", default=None, help="Explicit provider ID (xai, openai, deepseek, opencode, ollama, stepfun, openrouter, custom)")
    parser.add_argument("--model", default=None, help="Explicit model ID")
    parser.add_argument("--role", default=None, help="Worker role preset")
    parser.add_argument("--prompt", default=None, help="Prompt text")
    parser.add_argument("--files", nargs="+", default=None, help="Context file slices: path[:start[-end]]")
    parser.add_argument("--squad", action="store_true", help="Run two-stage parallel squad review")
    parser.add_argument("--squad-platform", default="xai")
    parser.add_argument("--squad-preset", choices=["code_review", "feature_design", "docs_and_qa", "deep_audit", "goldfish"], default="code_review")
    parser.add_argument("--max-concurrency", type=int, default=3)
    parser.add_argument("--ledger", action="store_true", help="Show trailing call ledger stats")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--reset-health", action="store_true", help="Reset circuit-breaker cooldowns")
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    if __package__:
        from . import ledger, router, squad
    else:
        import ledger
        import router
        import squad

    if args.reset_health:
        print(json.dumps(ledger.reset_health(), ensure_ascii=False, indent=2))
        return 0
    if args.ledger:
        print(json.dumps({"summary": ledger.summarize(days=args.days), "health": ledger.get_health()}, ensure_ascii=False, indent=2))
        return 0
    if args.status:
        print(json.dumps(AgentHub().status(offline=args.offline), ensure_ascii=False, indent=2))
        return 0
    if args.squad:
        rep = squad.run_squad(
            prompt=args.prompt or "",
            platform=args.squad_platform,
            preset=args.squad_preset,
            context_files=args.files,
            max_concurrency=args.max_concurrency,
            timeout=args.timeout,
        )
        print(json.dumps(rep, ensure_ascii=False, indent=2) if args.json else rep["principal_brief_markdown"])
        return 0
    if args.prompt:
        if args.tier:
            res = router.route_query(args.prompt, tier=args.tier, role=args.role, context_files=args.files, timeout=args.timeout)
        else:
            res = router.direct_query(args.platform or "xai", args.model, args.prompt, role=args.role, context_files=args.files, timeout=args.timeout)
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else res["response"])
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


def is_paid_route(platform: str, model: Optional[str]) -> bool:
    """Conservative paid-channel policy shared by dispatch and tier selection."""
    platform = AgentHub._normalize_platform(platform)
    if platform == "ollama":
        return False
    if platform == "opencode":
        return not str(model or "").endswith("-free")
    if __package__:
        from . import openai_compat_bridge
    else:
        import openai_compat_bridge
    if platform in openai_compat_bridge.PROVIDERS:
        cfg = openai_compat_bridge.resolve_provider_config(platform)
        return bool(cfg["requires_key"] or cfg["has_api_key"])
    return True
