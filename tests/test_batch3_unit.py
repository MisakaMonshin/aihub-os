"""Focused Batch 3 unit checks (no network)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import env_loader, multimodal, sync_skills


class Batch3UnitTests(unittest.TestCase):
    def test_vision_platform_gemini_defaults_to_gemini_model(self):
        with mock.patch.object(multimodal, "validate_image_inputs", return_value=[]), mock.patch.object(
            multimodal.router, "guarded_call"
        ) as guarded:
            guarded.side_effect = RuntimeError("stop-after-candidate")
            with self.assertRaises(RuntimeError):
                multimodal.vision_query("describe", ["x.png"], platform="gemini", tier="pro")
            plat, mod = guarded.call_args.args[0], guarded.call_args.args[1]
            self.assertEqual(plat, "gemini")
            self.assertTrue(str(mod).startswith("gemini"), mod)

    def test_gemini_vision_uses_header_not_query_key(self):
        captured = {}

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}).encode("utf-8")

        def fake_urlopen(req, timeout=0):
            captured["url"] = req.full_url
            captured["headers"] = {k.lower(): v for k, v in req.header_items()}
            return _Resp()

        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "test-gemini-key"}, clear=False), mock.patch(
            "urllib.request.urlopen", fake_urlopen
        ):
            res = multimodal._gemini_vision("gemini-2.5-flash", "hi", [], 5)
        self.assertTrue(res["ok"])
        self.assertNotIn("key=", captured["url"])
        self.assertEqual(captured["headers"].get("x-goog-api-key"), "test-gemini-key")

    def test_generate_image_rejects_gemini_and_edit(self):
        with self.assertRaises(NotImplementedError):
            multimodal.generate_image("cat", platform="gemini")
        with self.assertRaises(NotImplementedError):
            multimodal.generate_image("cat", images=["a.png"])

    def test_env_loader_does_not_override_existing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".env").write_text("AIHUB_TEST_BATCH3=from-file\n", encoding="utf-8", newline="\n")
            os.environ["AIHUB_TEST_BATCH3"] = "from-process"
            old_cwd = os.getcwd()
            try:
                os.chdir(root)
                env_loader.load_env()
                self.assertEqual(os.environ["AIHUB_TEST_BATCH3"], "from-process")
            finally:
                os.chdir(old_cwd)
                os.environ.pop("AIHUB_TEST_BATCH3", None)

    def test_sync_skips_forged_or_mismatched_marker(self):
        with tempfile.TemporaryDirectory() as td:
            src_root = Path(td) / "skills"
            skill = src_root / "demo-skill"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("# demo\n", encoding="utf-8", newline="\n")
            target = Path(td) / "target"
            dst = target / "demo-skill"
            dst.mkdir(parents=True)
            (dst / "SKILL.md").write_text("# user owned\n", encoding="utf-8", newline="\n")
            (dst / ".aihub-managed.json").write_text(
                json.dumps({"managed_by": "someone-else", "skill": "demo-skill"}),
                encoding="utf-8",
            )
            msg = sync_skills.sync_one(skill, target, dry_run=False)
            self.assertIn("SKIP unmanaged", msg)
            self.assertEqual((dst / "SKILL.md").read_text(encoding="utf-8"), "# user owned\n")


if __name__ == "__main__":
    unittest.main()
