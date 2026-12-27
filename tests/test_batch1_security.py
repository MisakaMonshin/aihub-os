"""Batch 1 P0 security regressions for AIHub-OSS (stdlib unittest)."""

from __future__ import annotations

import os
import sys
import unittest
from unittest import mock
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import agent_hub
import ledger
import multimodal
import openai_compat_bridge as bridge
import openai_proxy
import router
import upstream_guard


class Batch1SecurityTests(unittest.TestCase):
    def test_privacy_underscore_and_cjk_bearer(self) -> None:
        samples = (
            "DB_PASSWORD=synthetic-value",
            "SECRET_KEY=synthetic-value",
            "MYSQL_PASSWORD=synthetic-value",
            "\u4e2d\u6587Bearer synthetic-value",
        )
        for text in samples:
            clean, hits = upstream_guard.preflight_prompt_privacy(text)
            self.assertFalse(clean, msg=text)
            self.assertTrue(hits)
            red = upstream_guard.redact_sensitive(text)
            self.assertNotIn("synthetic-value", red)

    def test_path_escape_rejected(self) -> None:
        with self.assertRaises(PermissionError):
            agent_hub._resolve_context_path("../outside", base_dir=str(agent_hub.REPO_ROOT))

    def _handler(self, headers: dict):
        h = object.__new__(openai_proxy.OpenAIProxyHandler)
        h.headers = headers
        h.server = mock.Mock(allow_unauthenticated=False)
        h._send_error_json = mock.Mock()
        h.send_response = mock.Mock()
        h.send_header = mock.Mock()
        h.end_headers = mock.Mock()
        return h

    @mock.patch.dict(os.environ, {"AIHUB_PROXY_API_KEY": "synthetic-local", "AIHUB_PROXY_ALLOWED_ORIGINS": ""}, clear=False)
    def test_unknown_origin_rejected(self) -> None:
        h = self._handler({"Origin": "https://untrusted.invalid", "Host": "127.0.0.1:8787"})
        self.assertTrue(h._reject_if_untrusted())
        h._send_error_json.assert_called()

    @mock.patch.dict(os.environ, {"AIHUB_PROXY_API_KEY": "synthetic-local", "AIHUB_PROXY_ALLOWED_ORIGINS": ""}, clear=False)
    def test_options_rejects_unknown_origin_without_requiring_bearer(self) -> None:
        h = self._handler({"Origin": "https://evil.example", "Host": "127.0.0.1:8787"})
        h.do_OPTIONS()
        self.assertTrue(h._send_error_json.called)
        self.assertFalse(h.send_response.called)

    @mock.patch.dict(os.environ, {"AIHUB_PROXY_API_KEY": "synthetic-local", "AIHUB_PROXY_ALLOWED_ORIGINS": ""}, clear=False)
    def test_compare_digest_used_for_bearer(self) -> None:
        h = self._handler({"Host": "127.0.0.1:8787", "Authorization": "Bearer synthetic-local"})
        with mock.patch.object(openai_proxy.hmac, "compare_digest", return_value=True) as compare:
            self.assertFalse(h._reject_if_untrusted())
            compare.assert_called_once()
            args = compare.call_args[0]
            self.assertEqual(args[0], b"synthetic-local")
            self.assertEqual(args[1], b"synthetic-local")

    def test_error_json_redacts_secrets(self) -> None:
        h = self._handler({})
        h._send_json = mock.Mock()
        openai_proxy.OpenAIProxyHandler._send_error_json(h, 502, "DB_PASSWORD=synthetic-value")
        payload = h._send_json.call_args[0][1]
        self.assertNotIn("synthetic-value", str(payload))

    @mock.patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic-test"}, clear=False)
    def test_sse_midstream_failure_does_not_retry_whole_request(self) -> None:
        response = mock.MagicMock()
        response.headers = {"Content-Type": "text/event-stream"}
        response.__enter__.return_value = response
        response.__exit__.return_value = False
        with mock.patch.object(bridge.urllib.request, "urlopen", return_value=response) as send:
            with mock.patch.object(bridge, "_parse_sse_stream", side_effect=OSError("disconnected")):
                with self.assertRaises(OSError):
                    bridge.query("hello", provider="openai", stream=True)
            self.assertEqual(send.call_count, 1)

    def test_guarded_call_records_failure_and_skips_operation(self) -> None:
        operation = mock.Mock()
        with mock.patch.object(router, "_guarded_dispatch", side_effect=upstream_guard.GuardBlockedError("blocked")):
            with mock.patch.object(router.ledger, "record_call") as record:
                with self.assertRaises(upstream_guard.GuardBlockedError):
                    router.guarded_call("openai", "test", "hello", operation)
                operation.assert_not_called()
                self.assertFalse(record.call_args.kwargs.get("ok"))

    def test_vision_failure_is_redacted_and_recorded_once(self) -> None:
        calls = []
        with mock.patch.object(multimodal, "_openai_vision", side_effect=RuntimeError("DB_PASSWORD=synthetic-value")):
            with mock.patch.object(ledger, "record_call", side_effect=lambda **kw: calls.append(dict(kw))):
                with self.assertRaises(RuntimeError) as caught:
                    multimodal.vision_query(
                        "look",
                        images=["data:image/png;base64,iVBORw0KGgo="],
                        platform="openai",
                    )
        self.assertNotIsInstance(caught.exception, NameError)
        self.assertNotIn("synthetic-value", str(caught.exception))
        failures = [c for c in calls if c.get("ok") is False]
        self.assertEqual(len(failures), 1)

    def test_image_failure_is_redacted_and_missing_key_is_recorded(self) -> None:
        calls = []
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic-test-key"}, clear=False):
            with mock.patch.object(multimodal.urllib.request, "urlopen", side_effect=RuntimeError("DB_PASSWORD=synthetic-value")):
                with mock.patch.object(ledger, "record_call", side_effect=lambda **kw: calls.append(dict(kw))):
                    with self.assertRaises(RuntimeError) as caught:
                        multimodal.generate_image("draw a cat", platform="openai")
        self.assertNotIn("synthetic-value", str(caught.exception))
        self.assertEqual(len([c for c in calls if c.get("ok") is False]), 1)

        calls = []
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": ""}, clear=False):
            with mock.patch.object(ledger, "record_call", side_effect=lambda **kw: calls.append(dict(kw))):
                with self.assertRaises(RuntimeError):
                    multimodal.generate_image("draw a cat", platform="openai")
        self.assertEqual(len([c for c in calls if c.get("ok") is False]), 1)


if __name__ == "__main__":
    unittest.main()
