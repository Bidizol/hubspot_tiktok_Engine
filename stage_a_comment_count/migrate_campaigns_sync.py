#!/usr/bin/env python3

import os
import sqlite3
import shutil
from datetime import datetime, timezone

DB_FILE = "/home/pi/hubspot_tiktok/stage_a_comment_count/tiktok_metrics.db"

def main():
    if not os.path.isfile(DB_FILE):
        raise SystemExit(f"FATAL: Database not found: {DB_FILE}")

    # Connect and create a consistent backup before migration.
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_file = DB_FILE + f".before_metadata_v1_{stamp}"

    backup = sqlite3.connect(backup_file)
    conn.backup(backup)
    backup.close()

    print(f"Backup created: {backup_file}")

    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]

        if version >= 1:
            raise RuntimeError(
                f"Migration not required or already applied. "
                f"user_version={version}"
            )

        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }

        if "campaigns_sync" not in tables:
            raise RuntimeError("campaigns_sync table does not exist")

        columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(campaigns_sync)"
            )
        }

        required_old = {
            "campaign_id",
            "portal_id",
            "name",
            "url",
            "expire_date",
            "synced_at",
            "removed_at",
            "keywords",
            "total_comments_count",
        }

        missing = required_old - columns
        if missing:
            raise RuntimeError(
                f"Unexpected existing schema. Missing columns: {missing}"
            )

        # Refuse to proceed if the existing data cannot satisfy
        # the new composite uniqueness rule.
        duplicates = conn.execute("""
            SELECT portal_id, url, COUNT(*) AS n
            FROM campaigns_sync
            GROUP BY portal_id, url
            HAVING COUNT(*) > 1
        """).fetchall()

        if duplicates:
            raise RuntimeError(
                f"Duplicate (portal_id, url) pairs found: {len(duplicates)}"
            )

        conn.execute("BEGIN IMMEDIATE")

        conn.execute("""
            CREATE TABLE campaigns_sync_new (
                campaign_id TEXT PRIMARY KEY,
                portal_id TEXT NOT NULL,
                name TEXT,
                url TEXT NOT NULL,
                keywords TEXT,
                expire_date TEXT,

                status TEXT,
                deleted_at TEXT,
                created_at TEXT,
                updated_at TEXT,

                total_comments_count INTEGER NOT NULL DEFAULT 0,

                synced_at TEXT NOT NULL,

                -- Transitional compatibility column.
                -- Remove only after all code references are migrated.
                removed_at TEXT,

                UNIQUE(portal_id, url)
            )
        """)

        conn.execute("""
            INSERT INTO campaigns_sync_new (
                campaign_id,
                portal_id,
                name,
                url,
                keywords,
                expire_date,
                total_comments_count,
                synced_at,
                removed_at
            )
            SELECT
                campaign_id,
                portal_id,
                name,
                url,
                keywords,
                expire_date,
                total_comments_count,
                synced_at,
                removed_at
            FROM campaigns_sync
        """)

        conn.execute("DROP TABLE campaigns_sync")
        conn.execute("""
            ALTER TABLE campaigns_sync_new
            RENAME TO campaigns_sync
        """)

        conn.execute("""
            CREATE INDEX idx_csync_portal
            ON campaigns_sync(portal_id)
        """)

        conn.execute("PRAGMA user_version = 1")

        integrity = conn.execute(
            "PRAGMA integrity_check"
        ).fetchone()[0]

        if integrity != "ok":
            raise RuntimeError(
                f"Integrity check failed: {integrity}"
            )

        conn.commit()

        print("Migration completed successfully.")
        print("SQLite user_version:", conn.execute(
            "PRAGMA user_version"
        ).fetchone()[0])

        print("\nNew campaigns_sync schema:")
        for row in conn.execute(
            "PRAGMA table_info(campaigns_sync)"
        ):
            print(f"  {row['name']}: {row['type']}")

        print("\nCampaign rows preserved:",
              conn.execute(
                  "SELECT COUNT(*) FROM campaigns_sync"
              ).fetchone()[0])

        print("\nUnique indexes:")
        for index in conn.execute(
            "PRAGMA index_list(campaigns_sync)"
        ):
            print(" ", index["name"], "unique=", index["unique"])

        print("\nIntegrity:", integrity)

    except Exception:
        conn.rollback()
        print("Migration failed. Transaction rolled back.")
        print(f"Backup retained: {backup_file}")
        raise

    finally:
        conn.close()


if __name__ == "__main__":
    main()
