"""Offline package and provider regression checks."""

import importlib
import json
from pathlib import Path
import subprocess
import sys
import tomllib
import unittest


ROOT = Path(__file__).resolve().parents[1]


class PackagingTests(unittest.TestCase):
    def test_console_scripts(self):
        config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(config["project"]["dependencies"], [])
        self.assertEqual(config["tool"]["setuptools"]["packages"]["find"]["include"], ["scripts", "benchmarks", "academy", "skills"])
        entries = config["project"]["scripts"]
        expected = {
            "aihub": "agent_hub",
            "aihub-serve": "openai_proxy",
            "aihub-mcp": "aihub_mcp",
            "aihub-bench": "eval_bench",
            "aihub-sync": "sync_skills",
        }
        for name, module in expected.items():
            with self.subTest(name=name):
                self.assertEqual(entries[name], f"scripts.{module}:main")
                self.assertTrue(callable(importlib.import_module(f"scripts.{module}").main))

    def test_direct_offline_status(self):
        result = subprocess.run(
            [sys.executable, "-B", "scripts/agent_hub.py", "--status", "--offline"],
            cwd=ROOT, capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        status = json.loads(result.stdout)
        self.assertIsInstance(status, dict)
        self.assertIn("stepfun", status)

    def test_retired_bridge_removed(self):
        retired = "step" + "code"
        scripts = ROOT / "scripts"
        self.assertFalse((scripts / f"{retired}_bridge.py").exists())
        for path in [ROOT / ".env.example", ROOT / "README.md", *scripts.rglob("*")]:
            if path.is_file() and "__pycache__" not in path.parts:
                with self.subTest(path=path.name):
                    self.assertNotIn(retired, path.name.casefold())
                    self.assertFalse(retired in path.read_text(encoding="utf-8").casefold())
