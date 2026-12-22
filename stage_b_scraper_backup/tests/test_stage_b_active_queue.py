from __future__ import annotations

import sqlite3
import unittest

from stage_b_scraper.run_stage_b_from_sqlite import load_queue


class StageBActiveCampaignQueueTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            """
            CREATE TABLE campaigns_sync (
                campaign_id TEXT PRIMARY KEY,
                portal_id TEXT NOT NULL,
                name TEXT NOT NULL,
                url TEXT NOT NULL,
                keywords TEXT,
                total_comments_count INTEGER NOT NULL DEFAULT 0,
                scrape_status TEXT,
                status TEXT,
                deleted_at TEXT,
                removed_at TEXT
            )
            """
        )
        rows = [
            ("active", "p1", "Active", "https://www.tiktok.com/@a/video/1", "price", 10, "pending", "active", None, None),
            ("uppercase", "p1", "Uppercase", "https://www.tiktok.com/@b/video/2", "price", 20, "failed", " ACTIVE ", None, None),
            ("expired", "p1", "Expired", "https://www.tiktok.com/@c/video/3", "price", 30, "pending", "expired", None, None),
            ("blank", "p1", "Blank", "https://www.tiktok.com/@d/video/4", "price", 40, "pending", None, None, None),
            ("deleted", "p1", "Deleted", "https://www.tiktok.com/@e/video/5", "price", 50, "pending", "active", "2026-01-01", None),
            ("removed", "p1", "Removed", "https://www.tiktok.com/@f/video/6", "price", 60, "pending", "active", None, "2026-01-01"),
            ("completed", "p1", "Completed", "https://www.tiktok.com/@g/video/7", "price", 70, "completed", "active", None, None),
        ]
        self.conn.executemany(
            """
            INSERT INTO campaigns_sync (
                campaign_id, portal_id, name, url, keywords, total_comments_count,
                scrape_status, status, deleted_at, removed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )

    def tearDown(self):
        self.conn.close()

    def test_queue_contains_only_active_non_deleted_non_removed_pending_campaigns(self):
        rows = load_queue(self.conn)
        self.assertEqual([row["campaign_id"] for row in rows], ["active", "uppercase"])

    def test_forced_campaign_does_not_bypass_active_status_filter(self):
        self.assertEqual(load_queue(self.conn, force_campaign_id="expired"), [])
        self.assertEqual(
            [row["campaign_id"] for row in load_queue(self.conn, force_campaign_id="active")],
            ["active"],
        )

    def test_limit_is_applied_after_active_campaign_filter(self):
        rows = load_queue(self.conn, limit=1)
        self.assertEqual([row["campaign_id"] for row in rows], ["active"])


if __name__ == "__main__":
    unittest.main()
