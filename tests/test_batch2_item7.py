"""Batch 2 item 7 (scheme A): plain-text routing proxy keeps multi-turn roles."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import agent_hub
import openai_compat_bridge
import openai_proxy
import router

MULTI = [
    {"role": "system", "content": "You are terse."},
    {"role": "user", "content": "Name a color."},
    {"role": "assistant", "content": "Blue."},
    {"role": "user", "content": "And another?"},
]


class _FakeResp:
    def __init__(self, body: bytes):
        self._body = body
        self.headers = {"Content-Type": "application/json"}

    def read(self):
        return self._body

    def __iter__(self):
        return iter(self._body.splitlines(keepends=True))

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _post(base, body, token):
    req = urllib.request.Request(
        base + "/v1/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.read().decode("utf-8")


class Item7SchemeATests(unittest.TestCase):
    def _serve(self, tmp, **fns):
        srv = openai_proxy.create_server("127.0.0.1", 0, state_dir=Path(tmp), **fns)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv

    def test_proxy_passes_role_structured_messages_and_no_inline_rule(self):
        seen = {}

        def fake_route(prompt, tier="free", **kwargs):
            seen["prompt"] = prompt
            seen.update(kwargs)
            return {"ok": True, "platform": "xai", "model": "m", "response": "ok", "usage": {}}

        def fake_direct(platform, model, prompt, **kwargs):
            seen["prompt"] = prompt
            seen.update(kwargs)
            return {"ok": True, "platform": platform, "model": model, "response": "ok", "usage": {}}

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"AIHUB_PROXY_API_KEY": "t7", "AIHUB_PROXY_ALLOWED_ORIGINS": ""}):
            srv = self._serve(tmp, route_fn=fake_route, direct_fn=fake_direct)
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                _post(base, {"model": "tier/pro", "messages": MULTI, "tools": [{"type": "function"}], "temperature": 0.1}, "t7")
                self.assertEqual(seen.get("messages"), MULTI)
                self.assertIs(seen.get("inline_only"), False)
                self.assertNotIn("[system]", seen["prompt"])
                self.assertNotIn("tools", seen)
                self.assertNotIn("temperature", seen)
                seen.clear()
                raw = _post(base, {"model": "xai/grok-3-mini", "stream": True, "messages": MULTI}, "t7")
                self.assertIn("data: [DONE]", raw)
                self.assertEqual(seen.get("messages"), MULTI)
                self.assertIs(seen.get("inline_only"), False)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_end_to_end_upstream_body_keeps_roles_without_inline_rule(self):
        captured = []
        payload = json.dumps({"choices": [{"message": {"content": "Green."}}], "usage": {"prompt_tokens": 3, "completion_tokens": 1}}).encode()

        def fake_urlopen(req, timeout=None):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp(payload)

        hub = agent_hub.AgentHub()

        def route(prompt, tier="free", **kwargs):
            kwargs.pop("state_dir", None)
            with mock.patch.dict(router.TIER_CHAINS, {"pro": [("xai", "grok-3", {})]}):
                return router.route_query(prompt, tier="pro", hub=hub, state_dir=tmp_holder["d"], **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_holder = {"d": tmp}
            with mock.patch.dict(os.environ, {"AIHUB_PROXY_API_KEY": "t7", "AIHUB_PROXY_ALLOWED_ORIGINS": "", "XAI_API_KEY": "synthetic-test"}):
                srv = self._serve(tmp, route_fn=route)
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                try:
                    with mock.patch.object(openai_compat_bridge.urllib.request, "urlopen", side_effect=fake_urlopen):
                        out = _post(base, {"model": "tier/pro", "messages": MULTI}, "t7")
                finally:
                    srv.shutdown()
                    srv.server_close()
        self.assertIn("Green.", out)
        self.assertEqual(len(captured), 1)
        sent = captured[0]["messages"]
        self.assertEqual(sent, MULTI)
        blob = json.dumps(captured[0])
        self.assertNotIn("INLINE-ONLY", blob)
        self.assertNotIn("TASK:", blob)
        self.assertNotIn("tools", captured[0])
        self.assertNotIn("tool_calls", blob)

    def test_opencode_backend_gets_role_labeled_text(self):
        hub = agent_hub.AgentHub()
        with mock.patch.object(agent_hub, "opencode_bridge", create=True):
            pass
        import opencode_bridge
        with mock.patch.object(opencode_bridge, "query", return_value={"response": "x"}) as q:
            hub.dispatch("opencode", "fallback", inline_only=False, messages=MULTI)
        sent = q.call_args.kwargs.get("prompt")
        self.assertIn("[assistant]\nBlue.", sent)
        self.assertNotIn("INLINE-ONLY", sent)

    def test_readme_states_plain_text_proxy(self):
        readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
        self.assertIn("Plain-text routing proxy", readme)
        self.assertIn("tool_calls", readme)


PNG_1X1 = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="


class Item7FollowupTests(unittest.TestCase):
    def _serve(self, tmp, **fns):
        srv = openai_proxy.create_server("127.0.0.1", 0, state_dir=Path(tmp), **fns)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv

    def test_unknown_roles_are_rejected_with_400(self):
        import urllib.error

        calls = []

        def fake_route(prompt, tier="free", **kwargs):
            calls.append((prompt, kwargs))
            return {"ok": True, "platform": "xai", "model": "m", "response": "ok", "usage": {}}

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"AIHUB_PROXY_API_KEY": "t7", "AIHUB_PROXY_ALLOWED_ORIGINS": ""}):
            srv = self._serve(tmp, route_fn=fake_route)
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                for bad in ("tool", "function"):
                    msgs = [{"role": "user", "content": "Weather?"}, {"role": bad, "content": "sunny"}]
                    with self.assertRaises(urllib.error.HTTPError) as cm:
                        _post(base, {"model": "tier/pro", "messages": msgs}, "t7")
                    self.assertEqual(cm.exception.code, 400)
                    err = json.loads(cm.exception.read().decode("utf-8"))["error"]["message"]
                    self.assertIn("Unsupported message role", err)
                    self.assertIn(bad, err)
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    _post(base, {"model": "tier/pro", "stream": True, "messages": [{"role": "tool", "content": "x"}]}, "t7")
                self.assertEqual(cm.exception.code, 400)
            finally:
                srv.shutdown()
                srv.server_close()
        self.assertEqual(calls, [])
        with self.assertRaises(ValueError):
            openai_proxy.normalize_openai_messages([{"role": "tool", "content": "x"}])
        self.assertEqual(
            openai_proxy.normalize_openai_messages([{"role": "developer", "content": "d"}, {"role": "user", "content": "u"}]),
            [{"role": "developer", "content": "d"}, {"role": "user", "content": "u"}],
        )

    def test_image_request_vision_prompt_keeps_role_labels(self):
        seen = {}

        def fake_vision(prompt, images=None, **kwargs):
            seen["prompt"] = prompt
            seen["images"] = images
            seen.update(kwargs)
            return {"ok": True, "platform": "gemini", "model": "m", "response": "ok", "usage": {}}

        msgs = [
            {"role": "system", "content": "You are terse."},
            {"role": "user", "content": [{"type": "text", "text": "What color?"}, {"type": "image_url", "image_url": {"url": PNG_1X1}}]},
            {"role": "assistant", "content": "Blue."},
            {"role": "user", "content": "And the shape?"},
        ]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"AIHUB_PROXY_API_KEY": "t7", "AIHUB_PROXY_ALLOWED_ORIGINS": ""}):
            srv = self._serve(tmp, vision_fn=fake_vision)
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                _post(base, {"model": "tier/pro", "messages": msgs}, "t7")
            finally:
                srv.shutdown()
                srv.server_close()
        self.assertEqual(seen["prompt"], "[system]\nYou are terse.\n\n[user]\nWhat color?\n\n[assistant]\nBlue.\n\n[user]\nAnd the shape?")
        self.assertTrue(seen["images"])
        self.assertNotIn("messages", seen)
        self.assertNotIn("INLINE-ONLY", seen["prompt"])

    def test_readme_states_rejected_roles_and_image_transcript(self):
        readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
        self.assertIn("rejected with HTTP 400", readme)
        self.assertIn("role-labeled plain-text transcript", readme)


if __name__ == "__main__":
    unittest.main()
