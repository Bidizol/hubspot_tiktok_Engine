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
                total_comments_count INTEGER NOT NULL DEFAULT 0,
                scrape_status TEXT,
                status TEXT,
                deleted_at TEXT,
                removed_at TEXT
            )
            """
        )
        rows = [
            ("active", "p1", "Active", "https://www.tiktok.com/@a/video/1", 10, "pending", "active", None, None),
            ("uppercase", "p1", "Uppercase", "https://www.tiktok.com/@b/video/2", 20, "failed", " ACTIVE ", None, None),
            ("expired", "p1", "Expired", "https://www.tiktok.com/@c/video/3", 30, "pending", "expired", None, None),
            ("blank", "p1", "Blank", "https://www.tiktok.com/@d/video/4", 40, "pending", None, None, None),
            ("deleted", "p1", "Deleted", "https://www.tiktok.com/@e/video/5", 50, "pending", "active", "2026-01-01", None),
            ("removed", "p1", "Removed", "https://www.tiktok.com/@f/video/6", 60, "pending", "active", None, "2026-01-01"),
            ("completed", "p1", "Completed", "https://www.tiktok.com/@g/video/7", 70, "completed", "active", None, None),
            ("processing", "p1", "Processing", "https://www.tiktok.com/@h/video/8", 80, "processing", "active", None, None),
            ("unknown", "p1", "Unknown scrape state", "https://www.tiktok.com/@i/video/9", 90, "unexpected", "active", None, None),
        ]
        self.conn.executemany(
            """
            INSERT INTO campaigns_sync (
                campaign_id, portal_id, name, url, total_comments_count,
                scrape_status, status, deleted_at, removed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )

    def tearDown(self):
        self.conn.close()

    def test_queue_contains_all_active_non_deleted_non_removed_campaigns_regardless_of_scrape_status(self):
        rows = load_queue(self.conn)
        self.assertEqual(
            [row["campaign_id"] for row in rows],
            ["active", "uppercase", "completed", "processing", "unknown"],
        )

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
