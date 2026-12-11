#!/usr/bin/env python3
"""Compatibility entry point for the central SQLite migration runner."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from stage_a_comment_count.migrate_sqlite import main, migrate as _central_migrate


def migrate(db_path: Path, apply: bool) -> int:
    """Backward-compatible Python API; schema versioning remains centralized."""
    return _central_migrate(Path(db_path).expanduser().resolve(), apply)


if __name__ == "__main__":
    raise SystemExit(main())
