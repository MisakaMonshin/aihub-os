"""v2.5.1 follow-up regressions."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import agent_hub
import env_loader
import multimodal
import router
import upstream_guard


class BearerPreflightTests(unittest.TestCase):
    def test_ordinary_english_after_bearer_is_not_blocked(self) -> None:
        samples = (
            "Bearer token",
            "Bearer token.",
            "Bearer authentication",
            "Bearer checks",
            "set AIHUB_PROXY_API_KEY or let startup mint an ephemeral local Bearer token.",
        )
        for text in samples:
            clean, hits = upstream_guard.preflight_prompt_privacy(text)
            self.assertTrue(clean, msg=text)
            self.assertNotIn("bearer_header", hits)

    def test_readme_is_not_blocked_by_bearer_guard(self) -> None:
        readme = Path(__file__).resolve().parent.parent / "README.md"
        clean, hits = upstream_guard.preflight_prompt_privacy(readme.read_text(encoding="utf-8"))
        self.assertTrue(clean, msg=str(hits))

    def test_real_bearer_tokens_and_cjk_prefix_are_blocked(self) -> None:
        samples = (
            "Authorization: Bearer tok_abc.123",
            "Bearer synthetic-value",
            "\u4e2d\u6587Bearer synthetic-value",
            "Bearer aBcdEfGhIjKl",
            "Bearer qwxzvkplmnrt",
        )
        for text in samples:
            clean, hits = upstream_guard.preflight_prompt_privacy(text)
            self.assertFalse(clean, msg=text)
            self.assertIn("bearer_header", hits)


class ContextPathCwdTests(unittest.TestCase):
    def test_default_anchor_is_cwd_and_escape_is_rejected(self) -> None:
        old = os.getcwd()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "note.txt").write_text("hello from project\n", encoding="utf-8", newline="\n")
            try:
                os.chdir(root)
                resolved = agent_hub._resolve_context_path("note.txt")
                self.assertEqual(resolved, (root / "note.txt").resolve())
                packed = agent_hub.pack_context_files(["note.txt"])
                self.assertIn("hello from project", packed)
                prepared = router._prepare_prompt("summarize", None, ["note.txt"], None, True)
                self.assertIn("hello from project", prepared["prompt"])
                with self.assertRaises(PermissionError):
                    agent_hub._resolve_context_path("../outside.txt")
            finally:
                os.chdir(old)


class ImageDefaultModelTests(unittest.TestCase):
    def _selected(self, platform: str) -> list:
        seen = []

        def fake_guard(plat, mod, prompt, fn, **kwargs):
            seen.append((plat, mod))
            raise RuntimeError("stop-before-network")

        env = {"OPENAI_API_KEY": "synthetic-openai", "XAI_API_KEY": "synthetic-xai"}
        with mock.patch.dict(os.environ, env, clear=False):
            with mock.patch.object(multimodal.router, "guarded_call", side_effect=fake_guard):
                with mock.patch.object(multimodal.ledger, "record_call"):
                    with self.assertRaises(RuntimeError):
                        multimodal.generate_image("a cat", platform=platform, model=None)
        return seen

    def test_openai_platform_without_model_uses_gpt_image(self) -> None:
        self.assertEqual(self._selected("openai"), [("openai", "gpt-image-1")])

    def test_xai_platform_without_model_keeps_grok_image(self) -> None:
        self.assertEqual(self._selected("xai"), [("xai", "grok-2-image")])


class EnvInlineCommentTests(unittest.TestCase):
    def test_quoted_value_strips_inline_comment_and_quotes(self) -> None:
        old = os.getcwd()
        keys = ("V251_FOO", "V251_BAR", "V251_HASH", "V251_SQ")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".env").write_text(
                'V251_FOO="val" # comment\n'
                "V251_BAR=plain # comment\n"
                'V251_HASH="a # b"\n'
                "V251_SQ='sq' # c\n",
                encoding="utf-8",
                newline="\n",
            )
            saved = {k: os.environ.get(k) for k in keys}
            try:
                for k in keys:
                    os.environ.pop(k, None)
                os.chdir(root)
                env_loader.load_env()
                self.assertEqual(os.environ.get("V251_FOO"), "val")
                self.assertEqual(os.environ.get("V251_BAR"), "plain")
                self.assertEqual(os.environ.get("V251_HASH"), "a # b")
                self.assertEqual(os.environ.get("V251_SQ"), "sq")
            finally:
                os.chdir(old)
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
