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
import router

CST = timezone(timedelta(hours=8))


class LedgerAndRouterTests(unittest.TestCase):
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
            self.assertEqual((cands[-1]["platform"], cands[-1]["model"]), ("xai", "grok-3-mini"))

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
