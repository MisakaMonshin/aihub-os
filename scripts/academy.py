#!/usr/bin/env python3
"""Multi-Persona Roundtable Seminar & Engineering Knowledge Base Engine for AIHub-OSS."""

from __future__ import annotations

import concurrent.futures
import contextlib
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Dict, Iterator, List, Optional, Sequence

if __package__:
    from . import multimodal, router
else:
    import multimodal
    import router


_REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ARCHIVE_DIR = _REPO_ROOT / "academy" / "archive"
DEFAULT_LORE_DIR = _REPO_ROOT / "academy" / "lore"
_LORE_EXTS = (".md", ".markdown", ".txt", ".json")
_ARCHIVE_LOCK = threading.Lock()

FELLOWS: Dict[str, Dict[str, Any]] = {
    "architect": {
        "id": "architect",
        "display_name": "Systems Architect",
        "specialty": "Modularity, interface contracts, failure boundaries, and long-term maintainability",
        "system_prompt": "You are a principal systems architect. Analyze modularity, clean abstractions, failure isolation, and minimal high-leverage designs.",
    },
    "auditor": {
        "id": "auditor",
        "display_name": "Correctness & Concurrency Auditor",
        "specialty": "State invariants, thread/process locking, boundary edge cases, and atomic I/O",
        "system_prompt": "You are a strict correctness and concurrency auditor. Identify subtle races, lock ordering issues, boundary bugs, and exact code fixes.",
    },
    "reliability": {
        "id": "reliability",
        "display_name": "Reliability & Test Engineer",
        "specialty": "Reproducible failures, fault tolerance, circuit breakers, and regression test suites",
        "system_prompt": "You are a reliability engineer. Diagnose root causes, degraded fallback behavior, resource leaks, and design crisp regression tests.",
    },
    "security": {
        "id": "security",
        "display_name": "Security Reviewer",
        "specialty": "Input validation, SSRF/path traversal prevention, and credential redaction",
        "system_prompt": "You are a security engineer. Inspect inputs, URL/path handling, subprocess invocations, and error messages for leaks or injection risks.",
    },
    "synthesizer": {
        "id": "synthesizer",
        "display_name": "Technical Synthesizer",
        "specialty": "Cross-reviewer synthesis, conflict resolution, and concise executive briefs",
        "system_prompt": "You are a technical synthesizer. Reconcile independent reviewer reports, filter unverified claims, and produce an actionable summary.",
    },
}

SEMINAR_PRESETS: Dict[str, Dict[str, Any]] = {
    "audit": {"fellows": ["auditor", "reliability", "security"], "description": "Independent correctness, reliability, and security audit"},
    "architecture": {"fellows": ["architect", "security", "synthesizer"], "description": "Architecture design and contract review"},
    "crisis_triage": {"fellows": ["auditor", "reliability", "synthesizer"], "description": "Fast incident root-cause triage"},
}


@contextlib.contextmanager
def _archive_file_lock(target_dir: Path) -> Iterator[None]:
    lock_path = target_dir / ".archive.lock"
    with open(lock_path, "a+", encoding="utf-8") as lf:
        if os.name == "nt":
            import msvcrt

            lf.seek(0)
            msvcrt.locking(lf.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt

                with contextlib.suppress(OSError):
                    lf.seek(0)
                    msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                with contextlib.suppress(OSError):
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def resolve_fellow(identifier: str) -> Dict[str, Any]:
    key = str(identifier or "").strip().lower().replace("-", "_")
    if key not in FELLOWS:
        raise ValueError(f"Unknown fellow '{identifier}'. Choose from {sorted(FELLOWS)}")
    return dict(FELLOWS[key])


def list_lore_docs(lore_dir: Path = DEFAULT_LORE_DIR) -> List[Dict[str, Any]]:
    if not lore_dir.is_dir():
        return []
    docs: List[Dict[str, Any]] = []
    for p in sorted(lore_dir.iterdir()):
        if p.is_file() and p.suffix.lower() in _LORE_EXTS:
            docs.append({"id": p.stem, "filename": p.name, "bytes": p.stat().st_size})
    return docs


def get_lore_doc(name: str, *, max_chars: int = 20000, lore_dir: Path = DEFAULT_LORE_DIR) -> Dict[str, Any]:
    target = str(name or "").strip()
    if not lore_dir.is_dir():
        raise FileNotFoundError(f"Lore directory not found: {lore_dir}")
    for p in sorted(lore_dir.iterdir()):
        if p.is_file() and (p.stem == target or p.name == target):
            text = p.read_text(encoding="utf-8", errors="replace")
            return {"id": p.stem, "filename": p.name, "content": text[:max_chars], "truncated": len(text) > max_chars}
    raise FileNotFoundError(f"Lore document not found: {name}")


def search_lore(query: str, *, limit: int = 5, lore_dir: Path = DEFAULT_LORE_DIR) -> List[Dict[str, Any]]:
    terms = [t.lower() for t in re.split(r"\s+", str(query or "").strip()) if t]
    if not terms or not lore_dir.is_dir():
        return []
    hits: List[Dict[str, Any]] = []
    for p in sorted(lore_dir.iterdir()):
        if not p.is_file() or p.suffix.lower() not in _LORE_EXTS:
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        low = text.lower()
        score = sum(low.count(t) for t in terms)
        if score <= 0:
            continue
        first_idx = min((low.find(t) for t in terms if t in low), default=0)
        start = max(0, first_idx - 120)
        hits.append({"id": p.stem, "filename": p.name, "score": score, "excerpt": text[start : start + 360]})
    hits.sort(key=lambda x: x["score"], reverse=True)
    return hits[: max(1, int(limit))]


def ask_fellow(
    fellow: str,
    prompt: str,
    *,
    tier: Optional[str] = "pro",
    platform: Optional[str] = None,
    model: Optional[str] = None,
    images: Optional[Sequence[str]] = None,
    context_files: Optional[Sequence[Any]] = None,
    archive: bool = False,
    timeout: int = 120,
    caller: str = "cli",
    archive_dir: Path = DEFAULT_ARCHIVE_DIR,
) -> Dict[str, Any]:
    spec = resolve_fellow(fellow)
    full_prompt = f"{spec['system_prompt']}\n\n[Request]\n{prompt.strip()}"
    if images:
        res = multimodal.vision_query(prompt=full_prompt, images=images, tier=tier or "pro", platform=platform, model=model, timeout=timeout, caller=caller)
    elif platform:
        res = router.direct_query(platform, model, full_prompt, context_files=context_files, timeout=timeout, caller=caller)
    else:
        res = router.route_query(full_prompt, tier=tier or "pro", context_files=context_files, timeout=timeout, caller=caller)

    out = {"ok": True, "fellow": spec["id"], "display_name": spec["display_name"], **res}
    if archive:
        archive_dir.mkdir(parents=True, exist_ok=True)
        with _ARCHIVE_LOCK, _archive_file_lock(archive_dir):
            fname = f"{time.strftime('%Y%m%d_%H%M%S')}_{spec['id']}.json"
            p = archive_dir / fname
            p.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
            out["archive_path"] = str(p)
    return out


def run_seminar(
    topic: str,
    *,
    preset: Optional[str] = "audit",
    fellows: Optional[Sequence[str]] = None,
    rounds: Optional[int] = 2,
    tier_override: Optional[str] = "pro",
    context_files: Optional[Sequence[Any]] = None,
    archive: bool = True,
    timeout: int = 120,
    caller: str = "cli",
    archive_dir: Path = DEFAULT_ARCHIVE_DIR,
) -> Dict[str, Any]:
    chosen = list(fellows) if fellows else list(SEMINAR_PRESETS.get(preset or "audit", SEMINAR_PRESETS["audit"])["fellows"])
    resolved = [resolve_fellow(f) for f in chosen]
    theses: List[Dict[str, Any]] = []

    def _run_one(sp: Dict[str, Any]) -> Dict[str, Any]:
        return ask_fellow(sp["id"], f"Topic: {topic}", tier=tier_override or "pro", context_files=context_files, timeout=timeout, caller=caller)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(4, len(resolved)))) as pool:
        for res in pool.map(_run_one, resolved):
            theses.append(res)

    synthesis = None
    if int(rounds or 2) >= 2:
        joined = "\n\n".join(f"[{t['display_name']} ({t.get('platform')}:{t.get('model')})]\n{t.get('response', '')}" for t in theses)
        synthesis = ask_fellow("synthesizer", f"Synthesize theses on: {topic}\n\n{joined}", tier=tier_override or "pro", timeout=timeout, caller=caller)

    payload = {"ok": True, "topic": topic, "preset": preset, "fellows": [s["id"] for s in resolved], "round1_theses": theses, "synthesis": synthesis}
    if archive:
        archive_dir.mkdir(parents=True, exist_ok=True)
        with _ARCHIVE_LOCK, _archive_file_lock(archive_dir):
            p = archive_dir / f"{time.strftime('%Y%m%d_%H%M%S')}_seminar.json"
            p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            payload["archive_path"] = str(p)
    return payload
