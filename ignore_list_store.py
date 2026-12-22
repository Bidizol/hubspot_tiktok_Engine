"""SQLite Ignore List helpers shared by production Stages B and C.

Schema creation belongs exclusively to the central versioned migration.
These functions require an existing transaction/connection and never perform DDL.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Iterable


def keyword_scope_json(keywords: Iterable[str]) -> str:
    values = list(keywords)
    if not values or any(not isinstance(value, str) or not value.strip() for value in values):
        raise ValueError("Ignore List scope requires non-empty keywords")
    return json.dumps(values, ensure_ascii=False, separators=(",", ":"))


def load_processed_comment_ids(
    conn: sqlite3.Connection, video_id: str, keywords: Iterable[str]
) -> set[str]:
    video = str(video_id).strip()
    if not video:
        raise ValueError("Ignore List requires a video ID")
    scope = keyword_scope_json(keywords)
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ignore_list_comment_ids'"
    ).fetchone()
    if exists is None:
        raise RuntimeError("Ignore List tables are missing; apply SQLite schema migration v3")
    rows = conn.execute(
        """
        SELECT comment_id FROM ignore_list_comment_ids
        WHERE video_id = ? AND keyword_json = ?
        """,
        (video, scope),
    )
    return {str(row[0]) for row in rows}


def record_processed_comment_ids(
    conn: sqlite3.Connection,
    video_id: str,
    keywords: Iterable[str],
    comment_ids: Iterable[str],
    now_utc: str | None = None,
) -> int:
    """Insert processed IDs using the caller's transaction; never commit here."""
    video = str(video_id).strip()
    if not video:
        raise ValueError("Ignore List requires a video ID")
    scope = keyword_scope_json(keywords)
    normalized = set()
    for value in comment_ids:
        if value is None:
            continue
        if not isinstance(value, (str, int)) or isinstance(value, bool):
            raise ValueError("Ignore List comment IDs must be strings or integers")
        comment_id = str(value).strip()
        if comment_id:
            normalized.add(comment_id)
    if not normalized:
        return 0
    now = now_utc or datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        INSERT OR IGNORE INTO ignore_list_scopes
            (video_id, keyword_json, updated_at_utc)
        VALUES (?, ?, ?)
        """,
        (video, scope, now),
    )
    before = conn.total_changes
    conn.executemany(
        """
        INSERT OR IGNORE INTO ignore_list_comment_ids
            (video_id, keyword_json, comment_id, first_seen_at_utc)
        VALUES (?, ?, ?, ?)
        """,
        [(video, scope, value, now) for value in normalized],
    )
    inserted = conn.total_changes - before
    conn.execute(
        """
        UPDATE ignore_list_scopes SET updated_at_utc = ?
        WHERE video_id = ? AND keyword_json = ?
        """,
        (now, video, scope),
    )
    return inserted
