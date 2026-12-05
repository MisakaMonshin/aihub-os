"""Offline tests for openai_compat_bridge (xAI Grok, OpenAI, DeepSeek, Ollama, SSE, retry, batch fail_fast)."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import unittest
import urllib.error
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import openai_compat_bridge as bridge


class OpenAICompatBridgeTests(unittest.TestCase):
    def test_provider_config_and_secret_redaction(self) -> None:
        with mock.patch.dict(os.environ, {"XAI_API_KEY": "xai-test-secret", "XAI_BASE_URL": "https://api.x.ai/v1/"}, clear=False):
            cfg = bridge.resolve_provider_config("grok")
            self.assertEqual(cfg["provider"], "xai")
            self.assertTrue(cfg["ready"])
            self.assertEqual(cfg["base_url"], "https://api.x.ai/v1")
        with mock.patch.dict(os.environ, {}, clear=True):
            cfg_empty = bridge.resolve_provider_config("xai")
            self.assertFalse(cfg_empty["ready"])
            with self.assertRaises(RuntimeError) as ctx:
                bridge.query("hello", provider="xai")
            self.assertIn("XAI_API_KEY", str(ctx.exception))
        redacted = bridge._sanitize_error("Authorization: Bearer sk-secret-12345 rejected")
        self.assertNotIn("sk-secret-12345", redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_live_mock_sse_and_429_retry(self) -> None:
        attempts = {"n": 0}
        seen_auth = []

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                seen_auth.append(self.headers.get("Authorization"))
                length = int(self.headers.get("Content-Length") or "0")
                _ = self.rfile.read(length)
                attempts["n"] += 1
                if attempts["n"] == 1:
                    err = json.dumps({"error": {"message": "rate limited"}}).encode("utf-8")
                    self.send_response(HTTPStatus.TOO_MANY_REQUESTS)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return

                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "close")
                self.end_headers()
                chunks = [
                    {"choices": [{"delta": {"content": "Hello "}}]},
                    {"choices": [{"delta": {"content": "xAI "}}]},
                    {"choices": [{"delta": {"content": "Grok!"}}]},
                    {"choices": [], "usage": {"prompt_tokens": 8, "completion_tokens": 3}},
                ]
                for c in chunks:
                    self.wfile.write(f"data: {json.dumps(c)}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    time.sleep(0.02)
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}/v1"
            with mock.patch.dict(os.environ, {"XAI_API_KEY": "xai-dummy", "XAI_BASE_URL": base}):
                res = bridge.query("say hi", provider="xai", model="grok-3-mini", as_dict=True, timeout=10)
            self.assertEqual(attempts["n"], 2)
            self.assertEqual(seen_auth[-1], "Bearer xai-dummy")
            self.assertEqual(res["response"], "Hello xAI Grok!")
            self.assertEqual(res["usage"]["completion_tokens"], 3)
            self.assertIsNotNone(res["ttft_ms"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_batch_query_fail_fast_cancels_pending_and_preserves_slots(self) -> None:
        gate = threading.Event()

        def _fake_query(prompt, model=None, provider="xai", timeout=120, as_dict=True):
            if prompt == "boom":
                raise RuntimeError("fatal error")
            gate.wait(timeout=0.3)
            return {"ok": True, "platform": provider, "model": model or "grok-3-mini", "response": f"ok:{prompt}", "latency_s": 0.05}

        with mock.patch.object(bridge, "query", side_effect=_fake_query):
            out = bridge.batch_query(["boom", "slow1", "slow2"], provider="xai", max_concurrency=1, fail_fast=True)
        self.assertEqual(len(out), 3)
        self.assertFalse(out[0]["ok"])
        self.assertFalse(out[2]["ok"])
        self.assertIn("Cancelled", out[2]["error"])


if __name__ == "__main__":
    unittest.main()
