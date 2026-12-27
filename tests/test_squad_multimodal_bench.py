"""Offline tests for squad/goldfish orchestration, agent_hub concurrency, multimodal SSRF guards, opencode, and eval_bench."""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import agent_hub
import eval_bench
import multimodal
import opencode_bridge
import router
import squad


class SquadAndHubTests(unittest.TestCase):
    def setUp(self) -> None:
        router.reset_shared_guards()

    def test_goldfish_squad_worker_isolation_and_lead_fallback(self) -> None:
        class _Hub:
            def __init__(self) -> None:
                self.lead_calls = []

            @staticmethod
            def _normalize_platform(p: str) -> str:
                return p.strip().lower()

            def dispatch(self, *, platform: str, prompt: str, model: str | None = None, **kwargs):
                if "Team Lead" in prompt:
                    self.lead_calls.append((platform, model))
                    if model == "grok-3":
                        raise RuntimeError("transient overload")
                    return {
                        "result": json.dumps(
                            {
                                "verdict": "PASS",
                                "summary": "Verified diff cleanly.",
                                "basic_approved": ["clean formatting"],
                                "rejected_or_filtered": [],
                                "core_for_principal": [],
                            }
                        ),
                        "model": model,
                    }
                if "probe edge inputs" in prompt:
                    raise RuntimeError("worker timeout")
                return {"result": "diff verified OK", "model": model}

        with tempfile.TemporaryDirectory() as tmp:
            rep = squad.run_squad(
                "audit diff",
                platform="xai",
                preset="goldfish",
                archive=True,
                archive_dir=Path(tmp) / "archive",
                hub=_Hub(),
                state_dir=Path(tmp),
            )
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["preset"], "goldfish")
        self.assertEqual([w["name"] for w in rep["workers"]], ["diff_verifier", "contract_auditor", "edge_breaker"])
        self.assertEqual(rep["squad_summary"]["succeeded"], 2)
        self.assertEqual(rep["squad_summary"]["failed"], 1)
        self.assertEqual(rep["lead_review"]["model"], "grok-3-mini")
        self.assertEqual(rep["lead_review"]["fallback_from"], ["xai:grok-3"])

    def test_agent_hub_dispatch_crew_runs_concurrently_and_packs_files(self) -> None:
        hub = agent_hub.AgentHub()
        lock = threading.Lock()
        active = 0
        peak = 0

        def _fake_dispatch(platform, prompt, model=None, **kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.06)
            with lock:
                active -= 1
            return {"result": "ok", "model": model or "llama3.2"}

        with mock.patch.object(hub, "dispatch", side_effect=_fake_dispatch):
            rep = hub.dispatch_crew(["t1", "t2", "t3"], platform="ollama", max_concurrency=3)
        self.assertEqual(rep["crew_summary"]["succeeded"], 3)
        self.assertGreaterEqual(peak, 2)

        target_file = Path(__file__).resolve()
        packed = agent_hub.pack_context_files([f"{target_file}:1-5"])
        self.assertIn("1: ", packed)


class MultimodalSecurityAndBridgesTests(unittest.TestCase):
    def test_ssrf_mime_and_path_traversal_guards(self) -> None:
        with self.assertRaises(ValueError):
            multimodal.encode_image_input("https://example.com/evil.png")
        with self.assertRaises(ValueError):
            multimodal.encode_image_input("file:///etc/passwd")
        with self.assertRaises(ValueError):
            multimodal.detect_image_mime(b"NOT_AN_IMAGE_DATA")

        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        b64 = base64.b64encode(png_bytes).decode("ascii")
        url, meta = multimodal.encode_image_input(f"data:image/png;base64,{b64}")
        self.assertTrue(url.startswith("data:image/png;base64,"))
        self.assertEqual(meta["mime"], "image/png")

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                multimodal._resolve_output_path(tmp, "../escape.png", "png", 0, "p")
            safe = multimodal._resolve_output_path(tmp, "ok_out", "png", 0, "p")
            self.assertEqual(safe.parent, Path(tmp).resolve())
            self.assertEqual(safe.name, "ok_out.png")

    def test_opencode_offline_contracts(self) -> None:
        ndjson = "\n".join([
            json.dumps({"type": "text", "part": {"text": "Hello "}}),
            json.dumps({"type": "text", "part": {"text": "OpenCode"}}),
            json.dumps({"type": "step_finish", "part": {"cost": 0.0, "tokens": {"input": 10, "output": 5}}}),
        ])
        parsed = opencode_bridge._extract_ndjson_result(ndjson)
        self.assertEqual(parsed["response"], "Hello\nOpenCode")
        self.assertEqual(parsed["tokens"]["output"], 5)

    def test_eval_bench_golden_dataset_and_scoring(self) -> None:
        ds = eval_bench.load_dataset()
        self.assertEqual(len(ds["tasks"]), 40)
        self.assertTrue(eval_bench.detect_fake_tool_leak("<tool_call>foo</tool_call>"))
        self.assertFalse(eval_bench.detect_fake_tool_leak('{"answer": 42}'))
        score = eval_bench.score_response({"checks": {"json_valid": True, "required_keys": ["ok"], "exact_values": {"ok": True}}}, '{"ok": true}')
        self.assertTrue(score["passed"])


if __name__ == "__main__":
    unittest.main()


class Batch2Tests(unittest.TestCase):
    def test_standard_tokens(self):
        self.assertEqual(eval_bench._extract_token_counts({"prompt_tokens": 12, "completion_tokens": 3}), (12, 3, 15))

    def test_squad_accounting_and_lead_platform(self):
        calls = []
        def dispatch(hub, **kw):
            calls.append(kw)
            return {"result": '{"verdict":"PASS"}'}
        with mock.patch.object(squad.router, "_guarded_dispatch", side_effect=dispatch), mock.patch.object(squad.ledger, "record_call") as record:
            squad.run_squad(platform="xai", lead_platform="openai", jobs=["short", "a" * 30000], hub=object())
        workers = [c.kwargs for c in record.call_args_list if c.kwargs.get("tier") == "squad_worker"]
        self.assertEqual(sorted(w["prompt_chars"] for w in workers), sorted(len(c["prompt"]) for c in calls[:2]))
        self.assertEqual(max(len(c["prompt"]) for c in calls[:2]), 24000)
        self.assertEqual(calls[-1]["model"], "gpt-4.1")


    def test_bench_majority_and_token_alignment(self):
        target = eval_bench.parse_target("ollama:local")
        items = [{"id": "a", "category": "regular", "prompt": "a", "checks": {}}, {"id": "n", "category": "negative_controls", "prompt": "n", "checks": {}}]
        batch = [{"ok": True, "text": "answer", "usage": {"prompt_tokens": 10}}, {"ok": True, "text": "answer", "usage": {"prompt_tokens": 990}}]
        result = eval_bench._aggregate_target(target, items, [batch], ["regular"])
        metrics = result["metrics"]
        self.assertEqual(metrics["pass_majority_at_k"], metrics["maj_at_k"])
        self.assertEqual(metrics["pass_per_10k_tokens"], 1000.0)

    def test_reasoning_forwarded(self):
        import openai_compat_bridge
        target = eval_bench.parse_target("ollama:local@high")
        with mock.patch.object(openai_compat_bridge, "batch_query", return_value=[]) as batch:
            eval_bench._live_execute_target(target, [], max_concurrency=1, timeout=1)
        self.assertEqual(batch.call_args.kwargs["reasoning_effort"], "high")
