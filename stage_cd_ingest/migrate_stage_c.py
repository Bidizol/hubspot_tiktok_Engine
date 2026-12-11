#!/usr/bin/env python3
"""Compatibility entry point for the central SQLite migration runner.

Stage C no longer owns an independent migration version.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from stage_a_comment_count.migrate_sqlite import main

if __name__ == "__main__":
    raise SystemExit(main())
