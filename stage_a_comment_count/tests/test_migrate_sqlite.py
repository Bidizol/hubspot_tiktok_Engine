from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from stage_a_comment_count.migrate_sqlite import migrate


class CentralSQLiteMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "test.db"
        conn = sqlite3.connect(self.db)
        conn.executescript("""
            CREATE TABLE campaigns_sync (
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
                removed_at TEXT,
                UNIQUE(portal_id, url)
            );
            CREATE TABLE metrics_v2 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                url TEXT NOT NULL,
                status TEXT NOT NULL,
                comment_count INTEGER,
                error TEXT
            );
            INSERT INTO campaigns_sync (
                campaign_id, portal_id, name, url, keywords, total_comments_count, synced_at
            ) VALUES ('campaign-1', 'portal-1', 'Demo', 'https://tiktok.com/@demo/video/1', 'price', 12, 'now');
            INSERT INTO metrics_v2 (ts, url, status, comment_count)
            VALUES ('now', 'https://tiktok.com/@demo/video/1', 'ok', 12);
            PRAGMA user_version = 1;
        """)
        conn.commit()
        conn.close()

    def tearDown(self):
        self.temp.cleanup()

    def test_plan_only_does_not_change_schema_or_version(self):
        self.assertEqual(migrate(self.db, apply=False), 0)
        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertNotIn(
                "stage_c_status",
                {row[1] for row in conn.execute("PRAGMA table_info(campaigns_sync)")},
            )
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='comment_leads'"
            ).fetchone())
        finally:
            conn.close()

    def test_apply_is_additive_and_preserves_existing_rows(self):
        self.assertEqual(migrate(self.db, apply=True), 0)
        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 3)
            row = conn.execute(
                "SELECT campaign_id, total_comments_count FROM campaigns_sync"
            ).fetchone()
            self.assertEqual(row, ("campaign-1", 12))
            metric = conn.execute(
                "SELECT comment_count FROM metrics_v2"
            ).fetchone()
            self.assertEqual(metric, (12,))
            campaign_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(campaigns_sync)")
            }
            self.assertTrue({
                "scrape_status", "scraped_comment_count", "scrape_output_file",
                "total_likes_count", "stage_c_status", "new_leads_count",
            }.issubset(campaign_columns))
            metric_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(metrics_v2)")
            }
            self.assertTrue({"portal_id", "campaign_id", "like_count", "shared_count", "saved_count"}.issubset(metric_columns))
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='comment_leads'"
            ).fetchone())
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='content_sync_state_v2'"
            ).fetchone())
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ignore_list_scopes'"
            ).fetchone())
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ignore_list_comment_ids'"
            ).fetchone())
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            conn.close()

    def test_v2_migration_backfills_existing_lead_comment_ids(self):
        self.assertEqual(migrate(self.db, apply=True), 0)
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                """
                INSERT INTO comment_leads (
                    campaign_id, external_id, tiktok_comment_id, portal_id,
                    comment_text, matched_keyword, created_at, updated_at
                ) VALUES ('campaign-1', 'external-1', 'existing-comment-1',
                          'portal-1', 'What is the price?', 'price', 'now', 'now')
                """
            )
            conn.execute("DROP TABLE ignore_list_comment_ids")
            conn.execute("DROP TABLE ignore_list_scopes")
            conn.execute("PRAGMA user_version = 2")
            conn.commit()
        finally:
            conn.close()

        self.assertEqual(migrate(self.db, apply=True), 0)
        conn = sqlite3.connect(self.db)
        try:
            row = conn.execute(
                """
                SELECT portal_id, campaign_id, video_id, keyword_json, comment_id
                  FROM ignore_list_comment_ids
                """
            ).fetchone()
            self.assertEqual(
                row,
                ("portal-1", "campaign-1", "1", '["price"]', "existing-comment-1"),
            )
        finally:
            conn.close()

    def test_second_apply_is_idempotent(self):
        self.assertEqual(migrate(self.db, apply=True), 0)
        self.assertEqual(migrate(self.db, apply=True), 0)
        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM campaigns_sync").fetchone()[0], 1)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
