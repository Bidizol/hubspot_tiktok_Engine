"""SQLite persistence for keyword-matched TikTok comment IDs.

The store is intentionally narrow: it persists IDs only, scoped by video and
the exact ordered keyword list. It does not archive comment text or records.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable


SCHEMA_VERSION = 1


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class IgnoreListStore:
    """Transactional, video-and-keyword-scoped Ignore List storage."""

    def __init__(
        self,
        *,
        db_path: Path,
        video_id: str,
        keywords: Iterable[str],
        legacy_json_path: Path | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.video_id = str(video_id)
        self.keywords = tuple(keywords)
        self.keyword_json = json.dumps(
            list(self.keywords), ensure_ascii=False, separators=(",", ":")
        )
        self.legacy_json_path = (
            Path(legacy_json_path) if legacy_json_path is not None else None
        )
        if not self.video_id or not self.keywords or any(
            not isinstance(value, str) or not value.strip()
            for value in self.keywords
        ):
            raise ValueError("Ignore List requires a video ID and non-empty keywords")

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 10000")
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA synchronous = FULL")
        return connection

    def _initialize(self, connection: sqlite3.Connection) -> None:
        connection.execute("PRAGMA journal_mode = WAL")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"Ignore List database schema {version} is newer than supported "
                f"schema {SCHEMA_VERSION}"
            )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS ignore_list_scopes (
                video_id TEXT NOT NULL,
                keyword_json TEXT NOT NULL,
                legacy_imported INTEGER NOT NULL DEFAULT 0
                    CHECK (legacy_imported IN (0, 1)),
                updated_at_utc TEXT,
                PRIMARY KEY (video_id, keyword_json)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS ignore_list_comment_ids (
                video_id TEXT NOT NULL,
                keyword_json TEXT NOT NULL,
                comment_id TEXT NOT NULL CHECK (length(comment_id) > 0),
                first_seen_at_utc TEXT NOT NULL,
                PRIMARY KEY (video_id, keyword_json, comment_id),
                FOREIGN KEY (video_id, keyword_json)
                    REFERENCES ignore_list_scopes(video_id, keyword_json)
                    ON DELETE CASCADE
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_ignore_ids_scope "
            "ON ignore_list_comment_ids(video_id, keyword_json)"
        )
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _read_legacy_ids(self) -> set[str]:
        if self.legacy_json_path is None or not self.legacy_json_path.exists():
            return set()
        try:
            data = json.loads(self.legacy_json_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError(
                f"Legacy Ignore List cannot be read safely: {self.legacy_json_path}"
            ) from error
        if (
            not isinstance(data, dict)
            or data.get("video_id") != self.video_id
            or data.get("keywords") != list(self.keywords)
            or not isinstance(data.get("comment_ids"), list)
            or any(
                not isinstance(value, str) or not value
                for value in data["comment_ids"]
            )
        ):
            raise ValueError(
                "Legacy Ignore List is invalid or belongs to another video/keyword "
                f"scope: {self.legacy_json_path}"
            )
        return set(data["comment_ids"])

    def _ensure_scope(self, connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            INSERT OR IGNORE INTO ignore_list_scopes
                (video_id, keyword_json, legacy_imported)
            VALUES (?, ?, 0)
            """,
            (self.video_id, self.keyword_json),
        )

    def load_ids(self) -> set[str]:
        """Read IDs and import a valid legacy JSON file exactly once."""
        connection = self._connect()
        try:
            self._initialize(connection)
            connection.execute("BEGIN IMMEDIATE")
            self._ensure_scope(connection)
            scope = connection.execute(
                """
                SELECT legacy_imported FROM ignore_list_scopes
                WHERE video_id = ? AND keyword_json = ?
                """,
                (self.video_id, self.keyword_json),
            ).fetchone()

            if scope["legacy_imported"] == 0 and self.legacy_json_path is not None:
                legacy_ids = self._read_legacy_ids()
                if legacy_ids:
                    now = utc_now()
                    connection.executemany(
                        """
                        INSERT OR IGNORE INTO ignore_list_comment_ids
                            (video_id, keyword_json, comment_id, first_seen_at_utc)
                        VALUES (?, ?, ?, ?)
                        """,
                        [
                            (self.video_id, self.keyword_json, comment_id, now)
                            for comment_id in legacy_ids
                        ],
                    )
                if self.legacy_json_path.exists():
                    connection.execute(
                        """
                        UPDATE ignore_list_scopes SET legacy_imported = 1,
                            updated_at_utc = COALESCE(updated_at_utc, ?)
                        WHERE video_id = ? AND keyword_json = ?
                        """,
                        (utc_now(), self.video_id, self.keyword_json),
                    )

            rows = connection.execute(
                """
                SELECT comment_id FROM ignore_list_comment_ids
                WHERE video_id = ? AND keyword_json = ?
                """,
                (self.video_id, self.keyword_json),
            ).fetchall()
            connection.commit()
            return {row["comment_id"] for row in rows}
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def merge_ids(self, comment_ids: Iterable[str]) -> int:
        """Atomically insert IDs; return the number of newly inserted IDs."""
        normalized = set()
        for comment_id in comment_ids:
            if not isinstance(comment_id, str) or not comment_id:
                raise ValueError("Ignore List comment IDs must be non-empty strings")
            normalized.add(comment_id)

        connection = self._connect()
        try:
            self._initialize(connection)
            connection.execute("BEGIN IMMEDIATE")
            self._ensure_scope(connection)
            now = utc_now()
            before = connection.total_changes
            connection.executemany(
                """
                INSERT OR IGNORE INTO ignore_list_comment_ids
                    (video_id, keyword_json, comment_id, first_seen_at_utc)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (self.video_id, self.keyword_json, comment_id, now)
                    for comment_id in normalized
                ],
            )
            inserted = connection.total_changes - before
            connection.execute(
                """
                UPDATE ignore_list_scopes SET updated_at_utc = ?
                WHERE video_id = ? AND keyword_json = ?
                """,
                (now, self.video_id, self.keyword_json),
            )
            connection.commit()
            return inserted
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def count_ids(self) -> int:
        """Return the number of IDs in this exact video/keyword scope."""
        connection = self._connect()
        try:
            self._initialize(connection)
            row = connection.execute(
                """
                SELECT COUNT(*) AS count FROM ignore_list_comment_ids
                WHERE video_id = ? AND keyword_json = ?
                """,
                (self.video_id, self.keyword_json),
            ).fetchone()
            return int(row["count"])
        finally:
            connection.close()
