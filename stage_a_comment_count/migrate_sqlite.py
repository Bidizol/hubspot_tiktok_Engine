#!/usr/bin/env python3
"""Central, additive SQLite migration runner.

Version 1 is the campaign metadata baseline. Version 2 adds Stage A tracking,
Stage B output fields, and Stage C lead processing. Version 3 adds the
video/keyword-scoped Ignore List. Runtime stages never execute DDL.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ignore_list_store import record_processed_comment_ids
from keyword_matching import parse_keywords

VERSION = 3

CAMPAIGN_COLUMNS = {
    "previous_total_comments_count": "INTEGER",
    "comment_count_change": "INTEGER NOT NULL DEFAULT 0",
    "scrape_status": "TEXT NOT NULL DEFAULT 'idle'",
    "last_scraped_public_count": "INTEGER",
    "scrape_error": "TEXT",
    "scraped_comment_count": "INTEGER",
    "scrape_output_file": "TEXT",
    "total_likes_count": "INTEGER",
    "total_shared_count": "INTEGER",
    "total_saved_count": "INTEGER",
}
METRICS_V2_COLUMNS = {
    "portal_id": "TEXT",
    "campaign_id": "TEXT",
    "like_count": "INTEGER",
    "shared_count": "INTEGER",
    "saved_count": "INTEGER",
}
STAGE_C_COLUMNS = {
    "stage_c_status": "TEXT NOT NULL DEFAULT 'pending'",
    "stage_c_error": "TEXT",
    "stage_c_processed_at": "TEXT",
    "matching_comments_count": "INTEGER NOT NULL DEFAULT 0",
    "new_leads_count": "INTEGER NOT NULL DEFAULT 0",
}
CREATE_CONTENT_STATE_SQL = """
CREATE TABLE IF NOT EXISTS content_sync_state_v2 (
    campaign_id TEXT PRIMARY KEY,
    portal_id TEXT NOT NULL,
    name TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""
CREATE_LEADS_SQL = """
CREATE TABLE IF NOT EXISTS comment_leads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id TEXT NOT NULL,
    external_id TEXT NOT NULL,
    tiktok_comment_id TEXT,
    portal_id TEXT NOT NULL,
    tiktok_username TEXT NOT NULL DEFAULT '',
    comment_text TEXT NOT NULL,
    matched_keyword TEXT NOT NULL,
    sync_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (sync_status IN ('pending', 'synced', 'failed')),
    deal_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (deal_status IN ('pending', 'processing', 'completed', 'retry', 'failed')),
    supabase_lead_id TEXT,
    hubspot_deal_id TEXT,
    sync_attempts INTEGER NOT NULL DEFAULT 0,
    deal_attempts INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (campaign_id, external_id)
)
"""
CREATE_IGNORE_LIST_SQL = """
CREATE TABLE IF NOT EXISTS ignore_list_scopes (
    portal_id TEXT NOT NULL,
    campaign_id TEXT NOT NULL,
    video_id TEXT NOT NULL,
    keyword_json TEXT NOT NULL,
    updated_at_utc TEXT,
    PRIMARY KEY (portal_id, campaign_id, video_id, keyword_json)
);
CREATE TABLE IF NOT EXISTS ignore_list_comment_ids (
    portal_id TEXT NOT NULL,
    campaign_id TEXT NOT NULL,
    video_id TEXT NOT NULL,
    keyword_json TEXT NOT NULL,
    comment_id TEXT NOT NULL CHECK (length(comment_id) > 0),
    first_seen_at_utc TEXT NOT NULL,
    PRIMARY KEY (portal_id, campaign_id, video_id, keyword_json, comment_id),
    FOREIGN KEY (portal_id, campaign_id, video_id, keyword_json)
        REFERENCES ignore_list_scopes(portal_id, campaign_id, video_id, keyword_json)
        ON DELETE CASCADE
);
"""

INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_local_comment_leads_sync ON comment_leads(sync_status, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_local_comment_leads_deal ON comment_leads(deal_status, next_retry_at)",
    "CREATE INDEX IF NOT EXISTS idx_local_comment_leads_campaign ON comment_leads(campaign_id, deal_status)",
)


def _backup(conn: sqlite3.Connection, db_path: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = db_path.with_name(f"{db_path.name}.before_schema_v{VERSION}_{stamp}")
    backup = sqlite3.connect(str(backup_path))
    try:
        conn.backup(backup)
    finally:
        backup.close()
    return backup_path


def _backfill_ignore_list(conn: sqlite3.Connection) -> int:
    """Seed the Ignore List from existing local leads without copying comment text."""
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(comment_leads)")
    }
    required = {"campaign_id", "tiktok_comment_id"}
    if not required.issubset(columns):
        return 0

    grouped: dict[tuple[str, str, str, str], tuple[list[str], set[str]]] = {}
    rows = conn.execute(
        """
        SELECT cs.portal_id, cs.campaign_id, cs.url, cs.keywords, cl.tiktok_comment_id
          FROM comment_leads AS cl
          JOIN campaigns_sync AS cs ON cs.campaign_id = cl.campaign_id
         WHERE cl.tiktok_comment_id IS NOT NULL
           AND trim(CAST(cl.tiktok_comment_id AS TEXT)) <> ''
        """
    )
    for row in rows:
        url = str(row["url"] or "")
        match = re.search(r"/video/(\d+)(?:[/?#]|$)", url)
        if not match:
            continue
        video_id = match.group(1)
        keywords = parse_keywords(row["keywords"])
        if not keywords:
            continue
        keyword_json = json.dumps(
            keywords, ensure_ascii=False, separators=(",", ":")
        )
        portal_id = str(row["portal_id"] or "").strip()
        campaign_id = str(row["campaign_id"] or "").strip()
        if not portal_id or not campaign_id:
            continue
        key = (portal_id, campaign_id, video_id, keyword_json)
        if key not in grouped:
            grouped[key] = (keywords, set())
        grouped[key][1].add(str(row["tiktok_comment_id"]).strip())

    now = datetime.now(timezone.utc).isoformat()
    inserted = 0
    for (portal_id, campaign_id, video_id, _keyword_json), (keywords, ids) in grouped.items():
        inserted += record_processed_comment_ids(
            conn, portal_id, campaign_id, video_id, keywords, ids, now_utc=now
        )
    return inserted


def migrate(db_path: Path, apply: bool = False) -> int:
    if not db_path.is_file():
        raise FileNotFoundError(f"SQLite database not found: {db_path}")
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"SQLite integrity_check failed: {integrity}")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version not in (1, 2, VERSION):
            raise RuntimeError(
                f"Unsupported SQLite user_version={version}; expected 1, 2, or {VERSION}. "
                "Refusing to guess or downgrade the schema."
            )
        campaign_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(campaigns_sync)")
        }
        if not campaign_columns:
            raise RuntimeError("Required campaigns_sync table does not exist")
        required_v1 = {
            "campaign_id", "portal_id", "name", "url", "keywords", "expire_date",
            "status", "deleted_at", "created_at", "updated_at",
            "total_comments_count", "synced_at", "removed_at",
        }
        missing_v1 = sorted(required_v1 - campaign_columns)
        if missing_v1:
            raise RuntimeError("Version 1 baseline is incomplete; missing: " + ", ".join(missing_v1))

        metrics_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(metrics_v2)")
        }
        if not metrics_columns:
            raise RuntimeError("Required metrics_v2 table does not exist")
        required_metrics_v1 = {"id", "ts", "url", "status", "comment_count", "error"}
        missing_metrics_v1 = sorted(required_metrics_v1 - metrics_columns)
        if missing_metrics_v1:
            raise RuntimeError("metrics_v2 baseline is incomplete; missing: " + ", ".join(missing_metrics_v1))

        additions = {**CAMPAIGN_COLUMNS, **STAGE_C_COLUMNS}
        missing = {name: sql for name, sql in additions.items() if name not in campaign_columns}
        missing_metrics = {
            name: sql for name, sql in METRICS_V2_COLUMNS.items()
            if name not in metrics_columns
        }
        leads_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='comment_leads'"
        ).fetchone() is not None
        content_state_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='content_sync_state_v2'"
        ).fetchone() is not None
        lead_columns = (
            {row["name"] for row in conn.execute("PRAGMA table_info(comment_leads)")}
            if leads_exists else set()
        )
        required_lead_columns = {
            "campaign_id", "external_id", "tiktok_comment_id", "portal_id",
            "tiktok_username", "comment_text", "matched_keyword", "sync_status",
            "deal_status", "supabase_lead_id", "hubspot_deal_id",
            "created_at", "updated_at",
        }
        missing_lead_columns = sorted(required_lead_columns - lead_columns) if leads_exists else []
        content_state_columns = (
            {row["name"] for row in conn.execute("PRAGMA table_info(content_sync_state_v2)")}
            if content_state_exists else set()
        )
        required_content_state = {
            "campaign_id", "portal_id", "name", "relative_path", "updated_at",
        }
        missing_content_state_columns = (
            sorted(required_content_state - content_state_columns)
            if content_state_exists else []
        )
        print(f"Database: {db_path}")
        print(f"Current user_version: {version}")
        print(f"Integrity: {integrity}")
        print("Campaign columns to add: " + (", ".join(missing) if missing else "none"))
        print("metrics_v2 columns to add: " + (", ".join(missing_metrics) if missing_metrics else "none"))
        print("comment_leads: " + ("already exists" if leads_exists else "will be created"))
        if missing_lead_columns:
            print("comment_leads schema missing: " + ", ".join(missing_lead_columns))
        print("content_sync_state_v2: " + ("already exists" if content_state_exists else "will be created"))
        if missing_content_state_columns:
            print("content_sync_state_v2 schema missing: " + ", ".join(missing_content_state_columns))
        ignore_scopes_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ignore_list_scopes'"
        ).fetchone() is not None
        ignore_ids_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ignore_list_comment_ids'"
        ).fetchone() is not None
        ignore_scope_columns = (
            {row["name"] for row in conn.execute("PRAGMA table_info(ignore_list_scopes)")}
            if ignore_scopes_exists else set()
        )
        ignore_id_columns = (
            {row["name"] for row in conn.execute("PRAGMA table_info(ignore_list_comment_ids)")}
            if ignore_ids_exists else set()
        )
        missing_ignore_scope = sorted(
            {"portal_id", "campaign_id", "video_id", "keyword_json", "updated_at_utc"} - ignore_scope_columns
        ) if ignore_scopes_exists else []
        missing_ignore_ids = sorted(
            {"portal_id", "campaign_id", "video_id", "keyword_json", "comment_id", "first_seen_at_utc"} - ignore_id_columns
        ) if ignore_ids_exists else []
        print("Ignore List tables: " + ("already exist" if ignore_scopes_exists and ignore_ids_exists else "will be created"))
        if missing_ignore_scope:
            print("ignore_list_scopes schema missing: " + ", ".join(missing_ignore_scope))
        if missing_ignore_ids:
            print("ignore_list_comment_ids schema missing: " + ", ".join(missing_ignore_ids))
        print(f"Target user_version: {VERSION}")
        if version == VERSION and not missing and not missing_metrics and leads_exists and content_state_exists and not missing_lead_columns and not missing_content_state_columns and ignore_scopes_exists and ignore_ids_exists and not missing_ignore_scope and not missing_ignore_ids:
            print("Schema is already at the target version; no changes required.")
            return 0
        if not apply:
            print("PLAN ONLY: no changes made. Test on a copied database, then pass --apply.")
            return 0

        backup_path = _backup(conn, db_path)
        print(f"Safety backup: {backup_path}")
        conn.execute("BEGIN IMMEDIATE")
        try:
            for name, sql_type in missing.items():
                conn.execute(f"ALTER TABLE campaigns_sync ADD COLUMN {name} {sql_type}")
            for name, sql_type in missing_metrics.items():
                conn.execute(f"ALTER TABLE metrics_v2 ADD COLUMN {name} {sql_type}")
            conn.execute(CREATE_CONTENT_STATE_SQL)
            conn.execute(CREATE_LEADS_SQL)
            for statement in CREATE_IGNORE_LIST_SQL.split(';'):
                if statement.strip():
                    conn.execute(statement)
            backfilled_ignore_ids = _backfill_ignore_list(conn)
            if backfilled_ignore_ids:
                print(f"Ignore List IDs backfilled from existing comment_leads: {backfilled_ignore_ids}")
            ignore_scope_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(ignore_list_scopes)")
            }
            ignore_id_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(ignore_list_comment_ids)")
            }
            if {"portal_id", "campaign_id", "video_id", "keyword_json", "updated_at_utc"} - ignore_scope_columns:
                raise RuntimeError("ignore_list_scopes schema is incomplete")
            if {"portal_id", "campaign_id", "video_id", "keyword_json", "comment_id", "first_seen_at_utc"} - ignore_id_columns:
                raise RuntimeError("ignore_list_comment_ids schema is incomplete")
            content_state_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(content_sync_state_v2)")
            }
            required_content_state = {
                "campaign_id", "portal_id", "name", "relative_path", "updated_at",
            }
            missing_content_state = sorted(required_content_state - content_state_columns)
            if missing_content_state:
                raise RuntimeError(
                    "content_sync_state_v2 schema is incomplete; missing: "
                    + ", ".join(missing_content_state)
                )
            for statement in INDEX_SQL:
                conn.execute(statement)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_metrics_portal ON metrics_v2(portal_id, id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_metrics_campaign ON metrics_v2(campaign_id, id)")
            lead_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(comment_leads)")
            }
            required_lead_columns = {
                "campaign_id", "external_id", "tiktok_comment_id", "portal_id",
                "tiktok_username", "comment_text", "matched_keyword", "sync_status",
                "deal_status", "supabase_lead_id", "hubspot_deal_id",
                "created_at", "updated_at",
            }
            missing_lead_columns = sorted(required_lead_columns - lead_columns)
            if missing_lead_columns:
                raise RuntimeError("comment_leads schema is incomplete; missing: " + ", ".join(missing_lead_columns))
            conn.execute(f"PRAGMA user_version = {VERSION}")
            conn.commit()
        except Exception:
            conn.rollback()
            raise

        final_integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if final_integrity != "ok":
            raise RuntimeError(f"Post-migration integrity_check failed: {final_integrity}")
        final_version = conn.execute("PRAGMA user_version").fetchone()[0]
        print(f"Migration completed. user_version={final_version}; integrity={final_integrity}")
        return 0
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Apply versioned SQLite schema migrations.")
    parser.add_argument("--db", required=True, help="SQLite database path")
    parser.add_argument("--apply", action="store_true", help="back up and apply pending migrations")
    args = parser.parse_args(argv)
    try:
        return migrate(Path(args.db).expanduser().resolve(), args.apply)
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
