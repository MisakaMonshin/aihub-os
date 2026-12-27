"""Minimal dotenv loading without overriding the process environment."""
import os
import re
from pathlib import Path

def load_env():
    for path in dict.fromkeys([Path.cwd() / ".env", Path(__file__).resolve().parent.parent / ".env"]):
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line.startswith("export "):
                line = line[7:].lstrip()
            key, sep, value = line.partition("=")
            key = key.strip()
            if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            else:
                value = value.split(" #", 1)[0].rstrip()
            os.environ.setdefault(key, value)

    import sys
    for name in ("scripts.ledger", "ledger"):
        module = sys.modules.get(name)
        if module is not None:
            module.DEFAULT_STATE_DIR = Path(os.environ.get("AIHUB_STATE_DIR") or Path.home() / ".aihub" / "state")
    for name in ("scripts.multimodal", "multimodal"):
        module = sys.modules.get(name)
        if module is not None:
            module.DEFAULT_OUTPUT_DIR = Path(os.environ.get("AIHUB_IMAGE_DIR") or Path(os.environ.get("AIHUB_STATE_DIR") or Path.home() / ".aihub" / "state") / "generated_images")
