r"""Synchronize shared skills from skills/ to local AI coding tools.

Safely replaces only skill folders managed inside this repository while leaving
each tool's own built-in/third-party skills untouched.
"""

from __future__ import annotations

import json
import argparse
import os
import shutil
from pathlib import Path

SOURCE_ROOT = Path(__file__).resolve().parent.parent / "skills"
HOME = Path.home()

TARGETS: dict[str, Path] = {
    "antigravity": HOME / ".gemini" / "config" / "skills",
    "agents_shared": HOME / ".agents" / "skills",
    "codex": HOME / ".codex" / "skills",
    "cursor": HOME / ".cursor" / "skills",
}

IGNORE_PATTERNS = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store")


def discover_skills(only: set[str] | None = None) -> list[Path]:
    """Return valid skill directories under SOURCE_ROOT containing SKILL.md."""
    if not SOURCE_ROOT.is_dir():
        raise FileNotFoundError(f"Source skills directory not found: {SOURCE_ROOT}")
    skills: list[Path] = []
    for entry in sorted(SOURCE_ROOT.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir():
            continue
        if not (entry / "SKILL.md").is_file():
            continue
        if only and entry.name not in only:
            continue
        skills.append(entry)
    return skills


def _is_reparse_point(path: Path) -> bool:
    """Return True if path is a symlink or Windows NTFS junction/reparse point."""
    import stat
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return bool(attrs & reparse_flag)


def _remove_reparse_point(path: Path) -> None:
    """Unlink a symlink or Windows directory junction without descending into target."""
    try:
        os.rmdir(path)
    except OSError:
        os.unlink(path)


def _force_rmtree(path: Path) -> None:
    """Recursively delete a directory tree, handling junctions and read-only files."""
    import stat
    import sys

    if _is_reparse_point(path):
        _remove_reparse_point(path)
        return
    if not path.exists():
        return

    def _on_exc(func, target_path, exc):
        try:
            os.chmod(target_path, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
        func(target_path)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_on_exc)
    else:
        def _on_err(func, target_path, exc_info):
            _on_exc(func, target_path, exc_info[1])

        shutil.rmtree(path, onerror=_on_err)


def sync_one(skill_dir: Path, target_root: Path, dry_run: bool) -> str:
    """Copy a single skill folder into target_root/<skill_name> atomically."""
    import uuid

    dst = target_root / skill_dir.name
    dst_present = _is_reparse_point(dst) or dst.exists()
    marker = dst / ".aihub-managed.json"
    def _managed_marker_ok(path: Path) -> bool:
        if _is_reparse_point(path) or not path.is_file():
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            return False
        if not isinstance(data, dict):
            return False
        return data.get("managed_by") == "aihub-sync" and data.get("skill") == skill_dir.name

    if dst_present and not _managed_marker_ok(marker):
        return f"  [SKIP unmanaged] {dst}"
    if dry_run:
        state = "UPDATE" if dst_present else "CREATE"
        return f"  [{state}] {dst}"

    target_root.mkdir(parents=True, exist_ok=True)
    token = f"{os.getpid()}_{uuid.uuid4().hex[:8]}"
    staging = target_root / f".tmp_{skill_dir.name}_{token}"
    backup = target_root / f".bak_{skill_dir.name}_{token}"

    try:
        shutil.copytree(skill_dir, staging, ignore=IGNORE_PATTERNS)
        (staging / ".aihub-managed.json").write_text(json.dumps({"managed_by": "aihub-sync", "skill": skill_dir.name}) + "\n", encoding="utf-8", newline="\n")
        if _is_reparse_point(dst):
            _remove_reparse_point(dst)
        elif dst.exists():
            os.replace(dst, backup)

        try:
            os.replace(staging, dst)
        except Exception:
            if backup.exists() and not dst.exists():
                try:
                    os.replace(backup, dst)
                except OSError:
                    pass
            raise
    finally:
        if staging.exists() or _is_reparse_point(staging):
            try:
                _force_rmtree(staging)
            except OSError:
                pass
        if backup.exists():
            try:
                _force_rmtree(backup)
            except OSError:
                pass

    file_count = sum(len(files) for _, _, files in os.walk(dst))
    return f"  [OK] {dst} ({file_count} files)"


def main() -> int:
    if __package__:
        from .env_loader import load_env
    else:
        from env_loader import load_env
    load_env()
    parser = argparse.ArgumentParser(description="Sync shared skills from repo skills/ directory")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying disk")
    parser.add_argument("--only", help="Comma-separated skill names to sync (default: all)")
    parser.add_argument("--targets", help="Comma-separated target keys to sync (default: all)")
    args = parser.parse_args()

    only = {s.strip() for s in args.only.split(",") if s.strip()} if args.only else None
    selected_targets = (
        {t.strip() for t in args.targets.split(",") if t.strip()}
        if args.targets
        else set(TARGETS.keys())
    )

    unknown = selected_targets - set(TARGETS.keys())
    if unknown:
        print(f"Unknown targets: {', '.join(sorted(unknown))}")
        print(f"Available: {', '.join(sorted(TARGETS.keys()))}")
        return 2

    skills = discover_skills(only)
    if not skills:
        print("No matching skills found in", SOURCE_ROOT)
        return 1

    print(f"Skills ({len(skills)}): {', '.join(s.name for s in skills)}")
    errors = 0
    for name, target_root in TARGETS.items():
        if name not in selected_targets:
            continue
        print(f"[{name}] -> {target_root}")
        for skill_dir in skills:
            try:
                print(sync_one(skill_dir, target_root, args.dry_run))
            except OSError as exc:
                import sys

                errors += 1
                print(f"  [ERR] {target_root / skill_dir.name}: {exc}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
