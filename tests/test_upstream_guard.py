#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline, cross-platform unit tests for upstream_guard policy, state machine, and redaction."""

from __future__ import annotations

import math
from pathlib import Path
import sys
import threading
import time
import unittest

SCRIPTS_DIR = str(Path(__file__).resolve().parent.parent / "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import upstream_guard as ug


class TestUpstreamRiskPolicyAndRedaction(unittest.TestCase):
    def test_policy_validation_and_public_dict(self) -> None:
        pol = ug.UpstreamRiskPolicy(
            channel="demo",
            transport_mode="official_api",
            max_concurrency=2,
            max_per_minute=20,
            notes=("zero_probe",),
        )
        pub = pol.to_public_dict()
        self.assertEqual(pub["channel"], "demo")
        self.assertEqual(pub["transport_mode"], "official_api")
        self.assertEqual(pub["authorization_status"], "unknown")
        self.assertFalse(pub["allow_synthetic_probe"])
        self.assertFalse(pub["auto_route_allowed"])
        self.assertEqual(pub["notes"], ["zero_probe"])

        for bad_kwargs in (
            {"transport_mode": "unsupported_mode"},
            {"authorization_status": "maybe"},
            {"max_concurrency": 0},
            {"max_concurrency": True},
            {"max_concurrency": 99},
            {"max_per_minute": -1},
            {"cooldown_s": math.nan},
            {"cooldown_s": math.inf},
            {"rate_limit_cooldown_s": -1.0},
            {"acquire_timeout_s": 0.0},
        ):
            kw = {
                "channel": "bad",
                "transport_mode": "official_api",
                "max_concurrency": 1,
                "max_per_minute": 10,
            }
            kw.update(bad_kwargs)
            with self.assertRaises(ValueError, msg=str(bad_kwargs)):
                ug.UpstreamRiskPolicy(**kw)

    def test_oss_channel_policies_disable_synthetic_probes(self) -> None:
        for ch in ("openai", "xai", "deepseek", "openrouter", "stepfun", "ollama", "opencode", "custom"):
            pol = ug.get_channel_policy(ch)
            self.assertIsNotNone(pol, ch)
            assert pol is not None
            self.assertFalse(pol.allow_synthetic_probe)
            self.assertEqual(pol.authorization_status, "approved")
        self.assertIsNone(ug.get_channel_policy("nonexistent-channel"))

    def test_redact_sensitive_no_false_positive_and_covers_leaks(self) -> None:
        prose = "See upstream-risk-control-policy-v1.md for details"
        self.assertEqual(ug.redact_sensitive(prose), prose)

        fake_jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdef12345"
        short_jwt = "eyJhb.eyJzd.abcde"
        fake_sk = "sk-FakeTestKey9876543210"
        raw = (
            f"jwt={fake_jwt} sj={short_jwt} key={fake_sk} Authorization: Bearer tok_abc.123 "
            "Authorization: Basic dXNlcjpwYXNz "
            '{"token":"json_tok_\\"escaped\\"","apiKey":"api_key_val","deviceId":"dev_123","installId":"inst_456"} '
            "token=bare_tok_77 sessionKey=sess_88 "
            "https://example.invalid/p?token=qtok99&ok=1 "
            'Set-Cookie: operToken=opA val; operationToken="opB" | tail-kept '
            r"path=C:\Users\Alice Smith\secret.txt "
            "path2=C:/Users/Bob Jones/doc.txt"
        )
        cleaned = ug.redact_sensitive(raw)
        for leaked in (
            fake_jwt,
            short_jwt,
            fake_sk,
            "tok_abc.123",
            "dXNlcjpwYXNz",
            "json_tok_",
            "escaped",
            "api_key_val",
            "dev_123",
            "inst_456",
            "bare_tok_77",
            "sess_88",
            "qtok99",
            "opA",
            "opB",
            "Alice Smith",
            "Bob Jones",
        ):
            self.assertNotIn(leaked, cleaned, f"Leaked value: {leaked} in {cleaned}")
        self.assertIn("ok=1", cleaned)
        self.assertIn("| tail-kept", cleaned)
        self.assertIn("<USER_HOME>", cleaned)

        nested = ug.redact_obj({"deviceId": "d1", "ok": "upstream-risk-control-policy-v1", "items": [{"token": "t1"}]})
        self.assertEqual(nested["deviceId"], "<REDACTED>")
        self.assertEqual(nested["items"][0]["token"], "<REDACTED>")
        self.assertEqual(nested["ok"], "upstream-risk-control-policy-v1")

    def test_privacy_preflight_blocks_secrets_without_echoing(self) -> None:
        clean, findings = ug.preflight_prompt_privacy("See upstream-risk-control-policy-v1.md and solve FFT.")
        self.assertTrue(clean)
        self.assertEqual(findings, ())

        secret = "sk-SyntheticSecretValue123456"
        self.assertIn("?key=public_id", ug.redact_sensitive("https://example.invalid/item?key=public_id"))
        self.assertNotIn("UpperCaseSecret123", ug.redact_sensitive("key=SK-UpperCaseSecret123"))

        clean2, findings2 = ug.preflight_prompt_privacy(f"Please inspect {secret}")
        self.assertFalse(clean2)
        self.assertIn("api_key_sk", findings2)
        with self.assertRaises(ug.PrivacyPreflightError) as ctx:
            ug.assert_privacy_clean(f"Authorization: Bearer tok_supersecret999 {secret}")
        self.assertNotIn(secret, str(ctx.exception))
        self.assertNotIn("tok_supersecret999", str(ctx.exception))


class TestUpstreamRiskGuardStateMachine(unittest.TestCase):
    def _make_guard(self, now: list[float], *, max_conc: int = 2, max_pm: int = 0, cooldown: float = 60.0):
        sleeps: list[float] = []
        pol = ug.UpstreamRiskPolicy(
            channel="demo",
            transport_mode="official_api",
            max_concurrency=max_conc,
            max_per_minute=max_pm,
            auth_failure_threshold=3,
            cooldown_s=cooldown,
            rate_limit_cooldown_s=15.0,
            acquire_timeout_s=2.0,
        )

        def fake_sleep(sec: float) -> None:
            sleeps.append(sec)
            now[0] += max(0.05, sec)

        return ug.UpstreamRiskGuard(pol, clock=lambda: now[0], sleeper=fake_sleep), sleeps

    def test_synthetic_probe_blocked_without_side_effects(self) -> None:
        now = [100.0]
        guard, _ = self._make_guard(now, max_pm=5)
        with self.assertRaises(ug.SyntheticProbeBlockedError):
            guard.assert_not_synthetic_probe(True)
        with self.assertRaises(ug.SyntheticProbeBlockedError):
            with guard.slot(is_probe=True):
                pass
        snap = guard.snapshot()
        self.assertEqual(snap["circuit_state"], "closed")
        self.assertEqual(snap["consecutive_auth_failures"], 0)
        self.assertEqual(len(guard._window_hits), 0)

    def test_half_open_recovers_after_timeout_429_500_exception_and_interrupt(self) -> None:
        for scenario in ("unobserved", "rate_limit", "moderation", "error_500", "keyboard_interrupt"):
            with self.subTest(scenario=scenario):
                now = [100.0]
                guard, _ = self._make_guard(now, cooldown=60.0)
                guard.observe(401)
                guard.observe(403)
                guard.observe(401)
                self.assertEqual(guard.snapshot()["circuit_state"], "open")

                now[0] += 61.0
                self.assertEqual(guard.snapshot()["circuit_state"], "half_open")

                if scenario == "unobserved":
                    with guard.slot() as lease:
                        self.assertTrue(lease.is_half_open)
                elif scenario == "rate_limit":
                    with guard.slot() as lease:
                        lease.observe_rate_limit()
                elif scenario == "moderation":
                    with guard.slot() as lease:
                        lease.observe_moderation()
                elif scenario == "error_500":
                    with guard.slot() as lease:
                        lease.observe_error(500)
                elif scenario == "keyboard_interrupt":
                    with self.assertRaises(KeyboardInterrupt):
                        with guard.slot():
                            raise KeyboardInterrupt("aborted")

                snap = guard.snapshot()
                self.assertEqual(snap["circuit_state"], "open")
                self.assertFalse(snap["half_open_in_flight"])

                now[0] += 61.0
                with guard.slot() as lease:
                    self.assertTrue(lease.is_half_open)
                    lease.observe_success()
                self.assertEqual(guard.snapshot()["circuit_state"], "closed")

    def test_late_success_from_older_generation_does_not_close_new_circuit(self) -> None:
        now = [100.0]
        guard, _ = self._make_guard(now, cooldown=60.0)
        with guard.slot() as old_lease:
            guard.observe(401)
            guard.observe(401)
            guard.observe(401)
            self.assertEqual(guard.snapshot()["circuit_state"], "open")
            old_lease.observe_success()
        self.assertEqual(guard.snapshot()["circuit_state"], "open")

    def test_queued_request_rechecks_circuit_after_semaphore_acquire(self) -> None:
        now = [100.0]
        guard, _ = self._make_guard(now, max_conc=1, cooldown=60.0)
        entered = threading.Event()
        release = threading.Event()
        second_error: list[BaseException] = []

        def holder() -> None:
            with guard.slot() as lease:
                entered.set()
                release.wait(timeout=2.0)
                guard.observe(401)
                guard.observe(401)
                guard.observe(401)
                lease.observe_auth_failure(401)

        def waiter() -> None:
            try:
                with guard.slot():
                    pass
            except BaseException as exc:
                second_error.append(exc)

        t1 = threading.Thread(target=holder)
        t2 = threading.Thread(target=waiter)
        t1.start()
        self.assertTrue(entered.wait(timeout=1.0))
        t2.start()
        time.sleep(0.05)
        release.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        self.assertEqual(len(second_error), 1)
        self.assertIsInstance(second_error[0], ug.GuardBlockedError)

    def test_sliding_window_rate_limit(self) -> None:
        now = [100.0]
        guard, sleeps = self._make_guard(now, max_conc=2, max_pm=2, cooldown=60.0)
        with guard.slot() as l1:
            l1.observe_success()
        with guard.slot() as l2:
            l2.observe_success()
        with self.assertRaises(ug.GuardBlockedError) as ctx:
            with guard.slot():
                pass
        self.assertEqual(ctx.exception.code, "acquire_timeout")
        self.assertGreaterEqual(len(sleeps), 1)
        now[0] += 60.0
        with guard.slot() as l3:
            l3.observe_success()

    def test_failing_clock_still_releases_half_open_and_blocks_conservatively(self) -> None:
        now = [100.0]
        fail_clock = [False]

        def clock() -> float:
            if fail_clock[0]:
                raise RuntimeError("clock failure")
            return now[0]

        policy = ug.UpstreamRiskPolicy(
            channel="test_clock",
            transport_mode="official_api",
            authorization_status="approved",
            max_concurrency=1,
            max_per_minute=20,
            auth_failure_threshold=1,
            cooldown_s=30.0,
        )
        guard = ug.UpstreamRiskGuard(policy, clock=clock)
        with guard.slot() as l1:
            l1.observe_auth_failure(401)
        now[0] += 35.0
        gen_before = guard.snapshot()["generation"]

        with self.assertRaises(RuntimeError):
            with guard.slot() as l2:
                self.assertTrue(l2.is_half_open)
                fail_clock[0] = True
                l2.observe_auth_failure(401)

        fail_clock[0] = False
        now[0] += 999999.0
        snap = guard.snapshot()
        self.assertFalse(snap["half_open_in_flight"])
        self.assertGreater(snap["generation"], gen_before)
        self.assertTrue(snap["circuit_open"])
        self.assertTrue(snap["open_indefinite"])
        with self.assertRaises(ug.GuardBlockedError) as ctx:
            guard.check()
        self.assertEqual(ctx.exception.code, "circuit_open")


if __name__ == "__main__":
    unittest.main()
