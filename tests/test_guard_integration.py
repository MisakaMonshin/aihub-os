"""Offline checks for privacy boundaries and channel admission."""
import http.client
import json
import os
import threading
import unittest
from pathlib import Path
from unittest import mock

from scripts import openai_proxy, router, squad, upstream_guard as guard

MARKER = "x" * 20
KEY = "sk-" + MARKER
TOKEN = "Bearer " + MARKER


class GuardIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.hub = mock.Mock()
        self.hub._normalize_platform.return_value = "openai"
        self.channel = guard.UpstreamRiskGuard(guard.get_channel_policy("openai"))
        self.enterContext(mock.patch.dict(router._GUARDS, openai=self.channel))
        self.enterContext(mock.patch.object(router, "ledger"))
        self.enterContext(mock.patch.object(squad, "ledger"))

    def direct(self, prompt, **kwargs):
        return router.direct_query("openai", "test", prompt, hub=self.hub, **kwargs)

    def routed(self, prompt, **kwargs):
        return router.route_query(prompt, hub=self.hub, **kwargs)

    def blocked(self, fn, *args, **kwargs):
        with self.assertRaises(guard.PrivacyPreflightError) as caught:
            fn(*args, **kwargs)
        self.assertNotIn(MARKER, str(caught.exception))

    def test_router_preflight(self):
        with mock.patch.object(router, "resolve_candidates") as candidates:
            for query in (self.direct, self.routed):
                for secret in (KEY, TOKEN):
                    self.blocked(query, secret)
                with mock.patch.object(Path, "read_text", return_value="ok\n" + KEY):
                    self.blocked(query, "ok", context_files=[(str(__file__), 2, 2)])
            candidates.assert_not_called()
        self.hub.dispatch.assert_not_called()

    def test_route_stops_on_dispatch_privacy_error(self):
        candidates = [dict(platform=p, model="test", meta={}) for p in ("openai", "xai")]
        self.hub.dispatch.side_effect = guard.PrivacyPreflightError(("sensitive_pattern",))
        with mock.patch.object(router, "resolve_candidates", return_value=candidates):
            self.blocked(self.routed, "ok")
        self.hub.dispatch.assert_called_once()

    def test_squad_batch_and_lead(self):
        self.blocked(squad.run_squad, KEY, hub=self.hub)
        self.blocked(squad.run_squad, jobs=["ok", {"task": "ok", "context_text": TOKEN}], hub=self.hub)
        self.hub.dispatch.assert_not_called()
        self.hub.dispatch.return_value = KEY
        self.blocked(squad.run_squad, jobs=["ok"], hub=self.hub)
        self.hub.dispatch.assert_called_once()

    @mock.patch.dict(os.environ, AIHUB_PROXY_API_KEY="test-local-auth")
    def test_proxy_rejects_before_stream_or_image(self):
        dispatch = mock.Mock()
        with openai_proxy.create_server(port=0, route_fn=dispatch, direct_fn=dispatch,
                                        vision_fn=dispatch, image_fn=dispatch) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.01,))
            thread.start()
            try:
                for path, body in [
                    ("chat/completions", {"stream": True, "messages": [
                        {"role": "user", "content": [{"type": "text", "text": TOKEN}]}]}),
                    ("images/generations", {"prompt": KEY}),
                ]:
                    conn = http.client.HTTPConnection(*server.server_address, timeout=3)
                    try:
                        conn.request("POST", "/v1/" + path, json.dumps(body),
                                     {"Content-Type": "application/json", "Authorization": "Bearer test-local-auth"})
                        res = conn.getresponse()
                        self.assertEqual(res.status, 400)
                        self.assertEqual(json.load(res), {"error": {
                            "message": "Privacy preflight blocked request.",
                            "type": "invalid_request_error", "code": 400}})
                    finally:
                        conn.close()
            finally:
                server.shutdown()
                thread.join()
        dispatch.assert_not_called()

    def test_admission_and_settlement(self):
        with self.assertRaises(guard.SyntheticProbeBlockedError):
            self.direct("ok", is_probe=True)
        self.hub.dispatch.assert_not_called()
        self.hub.dispatch.side_effect = [RuntimeError("HTTP 401"), "ok", RuntimeError("HTTP 429")]
        with self.assertRaises(RuntimeError):
            self.direct("ok")
        self.assertEqual(self.channel.snapshot()["consecutive_auth_failures"], 1)
        self.direct("ok")
        self.assertEqual(self.channel.snapshot()["consecutive_auth_failures"], 0)
        with self.assertRaises(RuntimeError):
            self.direct("ok")
        self.assertTrue(self.channel.snapshot()["rate_limited"])
        with self.assertRaises(guard.GuardBlockedError):
            self.direct("ok")
        self.assertEqual(self.hub.dispatch.call_count, 3)

    def test_auth_breaker(self):
        self.hub.dispatch.side_effect = RuntimeError("HTTP 403")
        for _ in range(self.channel.failure_threshold):
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                self.direct("ok")
        self.assertTrue(self.channel.snapshot()["circuit_open"])
        with self.assertRaises(guard.GuardBlockedError):
            self.direct("ok")
        self.assertEqual(self.hub.dispatch.call_count, self.channel.failure_threshold)

    def test_public_golden_examples(self):
        raw = (Path(__file__).resolve().parents[1] / "benchmarks/golden_v1.json").read_text("utf-8")
        self.assertNotRegex(raw, r"(?i)[a-z]:[\\/]+aihub[\\/]|学院")
        tasks = {item["id"]: item for item in json.loads(raw)["tasks"]}
        task = tasks["cn_03"]
        roles = ["auditor", "evaluator", "prototyper"]
        self.assertEqual(task["checks"]["regex_all"][:3], roles)
        for role in roles:
            self.assertIn(f"`{role}`", task["prompt"])
