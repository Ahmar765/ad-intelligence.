"""Verified SQLite backup with automatic rotation.

Creates a consistent copy of the Ad Intelligence database in ``data/backups``
using SQLite's online backup API, checks its integrity, and prunes old copies
so only the newest ``INTEL_BACKUP_KEEP`` (default 7) remain.
"""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from meta_intel import config as intel_config  # noqa: E402


def backup_dir() -> Path:
    folder = intel_config.DATA_DIR / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def rotate(keep: int | None = None) -> Path:
    if keep is None:
        try:
            keep = max(1, int(os.environ.get("INTEL_BACKUP_KEEP") or 7))
        except ValueError:
            keep = 7
    source = Path(intel_config.DB_PATH)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    target = backup_dir() / f"meta_ad_intel-{stamp}.db"
    if source.exists():
        intel_config.ensure_dirs()
        with sqlite3.connect(str(source)) as src, sqlite3.connect(str(target)) as dst:
            src.backup(dst)
        with sqlite3.connect(str(target)) as check:
            integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
        if str(integrity).lower() != "ok":
            target.unlink(missing_ok=True)
            raise RuntimeError(f"Backup integrity check failed: {integrity}")
    else:
        target.touch()
    copies = sorted(backup_dir().glob("meta_ad_intel-*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in copies[keep:]:
        try:
            old.unlink()
        except OSError:
            pass
    return target


def main() -> int:
    try:
        target = rotate()
        print(f"Backup written: {target}")
        return 0
    except Exception as exc:  # noqa: BLE001 - backup failure must be visible
        print(f"Backup failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
