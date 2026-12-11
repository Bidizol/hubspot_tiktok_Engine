#!/usr/bin/env python3
"""Central, additive SQLite migration runner.

Version 1 is the existing Stage A baseline. Version 2 adds the Stage B
output fields and Stage C local lead-processing schema. Runtime stages must
never execute DDL or change PRAGMA user_version.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

VERSION = 2

STAGE_B_COLUMNS = {
    "scraped_comment_count": "INTEGER",
    "scrape_output_file": "TEXT",
}
STAGE_C_COLUMNS = {
    "stage_c_status": "TEXT NOT NULL DEFAULT 'pending'",
    "stage_c_error": "TEXT",
    "stage_c_processed_at": "TEXT",
    "matching_comments_count": "INTEGER NOT NULL DEFAULT 0",
    "new_leads_count": "INTEGER NOT NULL DEFAULT 0",
}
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
        if version not in (1, VERSION):
            raise RuntimeError(
                f"Unsupported SQLite user_version={version}; expected 1 or {VERSION}. "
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
            "previous_total_comments_count", "comment_count_change", "scrape_status",
            "last_scraped_public_count", "scrape_error",
        }
        missing_v1 = sorted(required_v1 - campaign_columns)
        if missing_v1:
            raise RuntimeError("Version 1 baseline is incomplete; missing: " + ", ".join(missing_v1))

        additions = {**STAGE_B_COLUMNS, **STAGE_C_COLUMNS}
        missing = {name: sql for name, sql in additions.items() if name not in campaign_columns}
        leads_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='comment_leads'"
        ).fetchone() is not None
        print(f"Database: {db_path}")
        print(f"Current user_version: {version}")
        print(f"Integrity: {integrity}")
        print("Campaign columns to add: " + (", ".join(missing) if missing else "none"))
        print("comment_leads: " + ("already exists" if leads_exists else "will be created"))
        print(f"Target user_version: {VERSION}")
        if version == VERSION and not missing and leads_exists:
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
            conn.execute(CREATE_LEADS_SQL)
            for statement in INDEX_SQL:
                conn.execute(statement)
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
