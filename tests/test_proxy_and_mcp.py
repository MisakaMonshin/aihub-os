"""Offline tests for openai_proxy HTTP/SSE gateway, aihub_mcp strict schemas, and academy seminar."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import academy
import aihub_mcp
import openai_proxy


class ProxyAndMCPTests(unittest.TestCase):
    def test_proxy_endpoints_sse_auth_and_loopback_guards(self) -> None:
        def _fake_route(prompt, tier="free", **kwargs):
            return {"ok": True, "platform": "xai", "model": f"grok:{tier}", "response": f"echo:{prompt}", "usage": {"prompt_tokens": 4, "completion_tokens": 3}, "latency_s": 0.02}

        def _fake_direct(platform, model, prompt, **kwargs):
            return {"ok": True, "platform": platform, "model": model or "default", "response": f"direct:{prompt}", "usage": {}, "latency_s": 0.02}

        with tempfile.TemporaryDirectory() as tmp:
          with mock.patch.dict(os.environ, {"AIHUB_PROXY_API_KEY": "synthetic-proxy-token", "AIHUB_PROXY_ALLOWED_ORIGINS": ""}):
            srv = openai_proxy.create_server("127.0.0.1", 0, route_fn=_fake_route, direct_fn=_fake_direct, state_dir=Path(tmp))
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            auth_h = {"Authorization": "Bearer synthetic-proxy-token"}
            try:
                with urllib.request.urlopen(urllib.request.Request(f"{base}/v1/models", headers=auth_h), timeout=5) as r:
                    models = [m["id"] for m in json.loads(r.read())["data"]]
                self.assertIn("xai/grok-3-mini", models)
                self.assertIn("tier/pro", models)

                req = urllib.request.Request(
                    f"{base}/v1/chat/completions",
                    data=json.dumps({"model": "tier/pro", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8"),
                    headers={"Content-Type": "application/json", **auth_h},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    body = json.loads(r.read())
                self.assertEqual(body["choices"][0]["message"]["content"], "echo:hi")

                req_sse = urllib.request.Request(
                    f"{base}/v1/chat/completions",
                    data=json.dumps({"model": "xai/grok-3-mini", "stream": True, "messages": [{"role": "user", "content": "stream"}]}).encode("utf-8"),
                    headers={"Content-Type": "application/json", **auth_h},
                    method="POST",
                )
                with urllib.request.urlopen(req_sse, timeout=5) as r:
                    sse_raw = r.read().decode("utf-8")
                self.assertIn("direct:stream", sse_raw)
                self.assertIn("data: [DONE]", sse_raw)

                with mock.patch.dict(os.environ, {"AIHUB_PROXY_API_KEY": "secret-token"}):
                    req_unauth = urllib.request.Request(f"{base}/v1/models")
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req_unauth, timeout=5)
                    self.assertEqual(ctx.exception.code, 401)
                    self.assertEqual(ctx.exception.headers.get("Connection", "").lower(), "close")
                    ctx.exception.close()
            finally:
                srv.shutdown()
                srv.server_close()

        with self.assertRaises(ValueError):
            openai_proxy.create_server("0.0.0.0", 8787)

    def test_mcp_strict_schemas_and_lore_search(self) -> None:
        init = aihub_mcp.handle_rpc_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "aihub-oss")

        tools_resp = aihub_mcp.handle_rpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tools = tools_resp["result"]["tools"]
        self.assertEqual(len(tools), 12)
        for tool in tools:
            self.assertFalse(tool["inputSchema"].get("additionalProperties", True), msg=tool["name"])
        squad_tool = next(t for t in tools if t["name"] == "aihub_squad")
        self.assertIn("goldfish", squad_tool["inputSchema"]["properties"]["preset"]["enum"])

        lore_list = aihub_mcp.handle_rpc_message({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "academy_list_lore", "arguments": {}}})
        docs = json.loads(lore_list["result"]["content"][0]["text"])["docs"]
        self.assertGreaterEqual(len(docs), 2)

        hits = academy.search_lore("goldfish")
        self.assertTrue(hits)

        bad_timeout = aihub_mcp.handle_rpc_message({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "aihub_ask", "arguments": {"prompt": "hi", "timeout": 99999}}})
        self.assertEqual(bad_timeout["error"]["code"], -32602)


if __name__ == "__main__":
    unittest.main()
