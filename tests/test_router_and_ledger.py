"""Offline tests for ledger, streaming speed metrics, circuit breakers, and semantic tier routing."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import ledger
import os
import agent_hub
import openai_compat_bridge
import opencode_bridge

import router

CST = timezone(timedelta(hours=8))


class LedgerAndRouterTests(unittest.TestCase):
    def tearDown(self) -> None:
        try:
            import router as _router
            _router.reset_shared_guards()
        except Exception:
            pass

    def test_record_summarize_cooldown_and_corrupt_health_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t0 = datetime(2026, 12, 5, 10, 0, 0, tzinfo=CST)
            ledger.record_call(caller="test", tier="pro", platform="xai", model="grok-3-mini", ok=True, latency_s=1.2, input_tokens=100, output_tokens=60, now=t0, state_dir=tmp)
            ledger.record_call(caller="test", tier="pro", platform="openai", model="gpt-4.1-mini", ok=False, latency_s=0.5, error="HTTP 429", now=t0, state_dir=tmp)
            summary = ledger.summarize(days=7, now=t0, state_dir=tmp)
            self.assertEqual(summary["total_calls"], 2)
            self.assertEqual(summary["succeeded"], 1)

            f1 = ledger.record_failure("xai", "grok-3-mini", "timeout", cooldown_s=100, now=t0, state_dir=tmp)
            f2 = ledger.record_failure("xai", "grok-3-mini", "timeout", cooldown_s=100, now=t0 + timedelta(seconds=10), state_dir=tmp)
            self.assertEqual(f1["effective_cooldown_s"], 100)
            self.assertEqual(f2["effective_cooldown_s"], 200)
            self.assertTrue(ledger.get_health(now=t0 + timedelta(seconds=20), state_dir=tmp)["xai:grok-3-mini"]["in_cooldown"])

            ledger.reset_health(state_dir=tmp)
            self.assertEqual(ledger.get_health(now=t0, state_dir=tmp), {})

            health_path = Path(tmp) / "health.json"
            health_path.write_text("{corrupt json", encoding="utf-8")
            recovered = ledger.get_health(now=t0, state_dir=tmp)
            self.assertEqual(recovered, {})
            self.assertTrue(list(Path(tmp).glob("health.corrupt.*.json")))

    def test_speed_metrics_and_buffered_burst_guard(self) -> None:
        real = ledger.compute_speed_metrics(output_tokens=200, text="x " * 120, latency_s=2.5, ttft_ms=400.0, gen_s=2.1, stream_chunks=25)
        self.assertEqual(real["ttft_ms"], 400.0)
        self.assertAlmostEqual(real["tok_s"], 95.2, places=1)
        self.assertAlmostEqual(real["e2e_tok_s"], 80.0, places=1)

        burst = ledger.compute_speed_metrics(output_tokens=500, text="x " * 300, latency_s=3.0, ttft_ms=2950.0, gen_s=0.05, stream_chunks=1)
        self.assertIsNone(burst["ttft_ms"])
        self.assertIsNone(burst["tok_s"])
        self.assertIsNotNone(burst["e2e_tok_s"])

    def test_route_query_cooldown_demotion_and_ledger_io_isolation(self) -> None:
        class _FakeHub:
            def __init__(self) -> None:
                self.calls = []

            @staticmethod
            def _normalize_platform(p: str) -> str:
                return p.strip().lower()

            @staticmethod
            def _recommended_model(p: str) -> str:
                return "grok-3-mini"

            def dispatch(self, *, platform: str, model: str, **kwargs):
                self.calls.append((platform, model))
                if platform == "xai":
                    raise RuntimeError("HTTP 429 rate limit")
                return {"result": "ok from fallback", "model": model, "usage": {"prompt_tokens": 10, "completion_tokens": 20}, "tok_s": "fast"}

        with tempfile.TemporaryDirectory() as tmp:
            t0 = datetime(2026, 12, 5, 12, 0, 0, tzinfo=CST)
            hub = _FakeHub()
            with mock.patch("router.ledger.record_call", side_effect=OSError("disk full")):
                res = router.route_query("hi", tier="pro", hub=hub, now=t0, state_dir=tmp)
            self.assertEqual(res["platform"], "deepseek")
            self.assertEqual(res["fallback_from"], ["xai:grok-3-mini"])
            self.assertEqual(len(hub.calls), 2)
            cands = router.resolve_candidates("pro", now=t0 + timedelta(seconds=5), state_dir=tmp)
            self.assertNotIn(("xai", "grok-3-mini"), [(c["platform"], c["model"]) for c in cands])

    def test_promo_expiry_gating(self) -> None:
        promo_chain = [("xai", "grok-promo", {"expires_at": "2026-12-01T00:00:00+08:00"})]
        with mock.patch.dict(router.TIER_CHAINS, {"free": promo_chain}):
            before = datetime(2026, 11, 30, 23, 59, 0, tzinfo=CST)
            after = datetime(2026, 12, 1, 0, 0, 0, tzinfo=CST)
            self.assertFalse(router.is_promo_expired("xai", "grok-promo", now=before))
            self.assertTrue(router.is_promo_expired("xai", "grok-promo", now=after))
            with tempfile.TemporaryDirectory() as tmp:
                self.assertEqual(len(router.resolve_candidates("free", now=before, state_dir=tmp)), 1)
                self.assertEqual(router.resolve_candidates("free", now=after, state_dir=tmp), [])


if __name__ == "__main__":
    unittest.main()


class Batch2RouterTests(unittest.TestCase):
    def test_earliest_probe_only(self):
        chain = [("ollama", "a", {}), ("ollama", "b", {})]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(router.TIER_CHAINS, {"free": chain}):
            ledger.record_failure("ollama", "a", "timeout", cooldown_s=100, now=1000, state_dir=tmp)
            ledger.record_failure("ollama", "b", "timeout", cooldown_s=50, now=1000, state_dir=tmp)
            hub = mock.Mock()
            hub.dispatch.return_value = {"result": "ok"}
            result = router.route_query("hello", hub=hub, now=1001, state_dir=tmp)
            self.assertEqual(hub.dispatch.call_count, 1)
            self.assertEqual(hub.dispatch.call_args.kwargs["model"], "b")
            self.assertTrue(result["attempts"][0]["probe_cooled"])

    def test_paid_exclusion_and_unknown_credits(self):
        chain = [("xai", "grok-3", {}), ("ollama", "local", {})]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(router.TIER_CHAINS, {"free": chain}):
            hub = mock.Mock()
            hub.dispatch.return_value = {"result": "ok"}
            with mock.patch.object(ledger, "record_call") as record:
                router.route_query("hello", hub=hub, allow_paid=False, state_dir=tmp)
            self.assertEqual(hub.dispatch.call_args.kwargs["platform"], "ollama")
            self.assertFalse(hub.dispatch.call_args.kwargs["allow_paid"])
            self.assertEqual(record.call_args.kwargs["credits_source"], ledger.CREDITS_NOT_REPORTED)
        with self.assertRaisesRegex(ValueError, "allow_paid=False"):
            router.agent_hub.AgentHub().dispatch("xai", "hello", allow_paid=False)


class _FakeHTTPResponse:
    def __init__(self, body: bytes, content_type: str) -> None:
        self._body = body
        self.headers = {"Content-Type": content_type}

    def read(self) -> bytes:
        return self._body

    def __iter__(self):
        return iter(self._body.splitlines(keepends=True))

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class CreditProvenanceTests(unittest.TestCase):
    def _bridge_query(self, payload, *, sse: bool = False):
        if sse:
            lines = []
            for chunk in payload:
                lines.append("data: " + json.dumps(chunk))
                lines.append("")
            lines.append("data: [DONE]")
            lines.append("")
            body = ("\n".join(lines)).encode("utf-8")
            ctype = "text/event-stream"
        else:
            body = json.dumps(payload).encode("utf-8")
            ctype = "application/json"
        response = _FakeHTTPResponse(body, ctype)
        with mock.patch.dict(os.environ, {"XAI_API_KEY": "synthetic-test"}, clear=False):
            with mock.patch.object(openai_compat_bridge.urllib.request, "urlopen", return_value=response):
                return openai_compat_bridge.query(
                    "hello", provider="xai", model="grok-3-mini", as_dict=True, stream=sse, timeout=10
                )

    def test_bridge_unknown_cost_is_not_reported_zero(self) -> None:
        res = self._bridge_query({
            "model": "grok-3-mini",
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        })
        self.assertIsNone(res["total_credits"])
        self.assertEqual(res["credits_source"], ledger.CREDITS_NOT_REPORTED)
        parsed = router._extract_dispatch_payload(res, "xai", "grok-3-mini")
        self.assertEqual(parsed["credits_source"], ledger.CREDITS_NOT_REPORTED)

    def test_bridge_reported_zero_stays_reported(self) -> None:
        res = self._bridge_query({
            "model": "grok-3-mini",
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1, "cost": 0.0},
        })
        self.assertEqual(res["total_credits"], 0.0)
        self.assertIsNone(res["credits_source"])
        parsed = router._extract_dispatch_payload(res, "xai", "grok-3-mini")
        self.assertEqual(parsed["cost_credits"], 0.0)
        self.assertIsNone(parsed["credits_source"])

    def test_bridge_sse_reported_cost_and_unknown(self) -> None:
        unknown = self._bridge_query([
            {"choices": [{"delta": {"content": "ok"}}]},
            {"choices": [], "usage": {"prompt_tokens": 2, "completion_tokens": 1}},
        ], sse=True)
        self.assertIsNone(unknown["total_credits"])
        self.assertEqual(unknown["credits_source"], ledger.CREDITS_NOT_REPORTED)
        reported = self._bridge_query([
            {"choices": [{"delta": {"content": "ok"}}]},
            {"choices": [], "usage": {"prompt_tokens": 2, "completion_tokens": 1, "cost": 1.25}},
        ], sse=True)
        self.assertEqual(reported["total_credits"], 1.25)
        self.assertIsNone(reported["credits_source"])
        parsed = router._extract_dispatch_payload(reported, "xai", "grok-3-mini")
        self.assertEqual(parsed["cost_credits"], 1.25)
        self.assertIsNone(parsed["credits_source"])

    def test_opencode_cost_survives_hub_dispatch(self) -> None:
        hub = agent_hub.AgentHub()
        with mock.patch.object(opencode_bridge, "query", return_value={
            "response": "ok",
            "model": "opencode/deepseek-v4.1-flash-free",
            "cost": 1.25,
            "tokens": {"input": 1, "output": 1},
            "elapsed_sec": 0.2,
        }):
            out = hub.dispatch("opencode", "hello", return_usage=True, inline_only=False)
        self.assertEqual(out["cost"], 1.25)
        parsed = router._extract_dispatch_payload(out, "opencode", "opencode/deepseek-v4.1-flash-free")
        self.assertEqual(parsed["cost_credits"], 1.25)
        self.assertIsNone(parsed["credits_source"])

        with mock.patch.object(opencode_bridge, "query", return_value={
            "response": "ok",
            "model": "opencode/deepseek-v4.1-flash-free",
            "cost": None,
            "tokens": {"input": 1, "output": 1},
            "elapsed_sec": 0.2,
        }):
            missing = hub.dispatch("opencode", "hello", return_usage=True, inline_only=False)
        self.assertIsNone(missing["cost"])
        parsed_missing = router._extract_dispatch_payload(missing, "opencode", "opencode/deepseek-v4.1-flash-free")
        self.assertEqual(parsed_missing["credits_source"], ledger.CREDITS_NOT_REPORTED)

        with mock.patch.object(opencode_bridge, "query", return_value={
            "response": "ok",
            "model": "opencode/deepseek-v4.1-flash-free",
            "cost": 0.0,
            "tokens": {"input": 1, "output": 1},
            "elapsed_sec": 0.2,
        }):
            zero = hub.dispatch("opencode", "hello", return_usage=True, inline_only=False)
        parsed_zero = router._extract_dispatch_payload(zero, "opencode", "opencode/deepseek-v4.1-flash-free")
        self.assertEqual(parsed_zero["cost_credits"], 0.0)
        self.assertIsNone(parsed_zero["credits_source"])

    def test_opencode_parser_missing_cost_is_none(self) -> None:
        missing = opencode_bridge._extract_ndjson_result("\n".join([
            json.dumps({"type": "text", "part": {"text": "Hello"}}),
            json.dumps({"type": "step_finish", "part": {"tokens": {"input": 1, "output": 1}}}),
        ]))
        self.assertIsNone(missing["cost"])
        zero = opencode_bridge._extract_ndjson_result("\n".join([
            json.dumps({"type": "text", "part": {"text": "Hello"}}),
            json.dumps({"type": "step_finish", "part": {"cost": 0.0, "tokens": {"input": 1, "output": 1}}}),
        ]))
        self.assertEqual(zero["cost"], 0.0)

    def test_route_records_bridge_unknown_credits(self) -> None:
        chain = [("ollama", "local", {})]
        bridge_shape = {
            "result": "ok",
            "response": "ok",
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            "total_credits": None,
            "credits_source": ledger.CREDITS_NOT_REPORTED,
        }
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(router.TIER_CHAINS, {"free": chain}):
            hub = mock.Mock()
            hub.dispatch.return_value = bridge_shape
            with mock.patch.object(ledger, "record_call") as record:
                router.route_query("hello", hub=hub, state_dir=tmp)
            self.assertEqual(record.call_args.kwargs["credits_source"], ledger.CREDITS_NOT_REPORTED)
