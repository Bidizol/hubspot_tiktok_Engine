from __future__ import annotations

import sqlite3
import unittest

from stage_b_scraper.run_stage_b_from_sqlite import update_campaign


class StageBRequeuesStageCTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("""
            CREATE TABLE campaigns_sync (
                campaign_id TEXT PRIMARY KEY,
                scrape_status TEXT,
                scrape_error TEXT,
                last_scraped_public_count INTEGER,
                scraped_comment_count INTEGER,
                scrape_output_file TEXT,
                stage_c_status TEXT,
                stage_c_error TEXT
            )
        """)
        self.conn.execute("""
            INSERT INTO campaigns_sync (
                campaign_id, scrape_status, stage_c_status, stage_c_error
            ) VALUES ('campaign-1', 'processing', 'completed', 'old error')
        """)

    def tearDown(self):
        self.conn.close()

    def test_new_stage_b_output_requeues_stage_c(self):
        update_campaign(
            self.conn,
            "campaign-1",
            "completed",
            last_scraped_count=100,
            scraped_comment_count=80,
            output_file="/tmp/Content/portal/Campaign.json",
        )
        row = self.conn.execute(
            "SELECT scrape_status, stage_c_status, stage_c_error FROM campaigns_sync"
        ).fetchone()
        self.assertEqual(row, ("completed", "pending", None))

    def test_stage_b_failure_does_not_reset_stage_c_state(self):
        update_campaign(
            self.conn,
            "campaign-1",
            "failed",
            error="simulated scraper failure",
        )
        row = self.conn.execute(
            "SELECT scrape_status, stage_c_status, stage_c_error FROM campaigns_sync"
        ).fetchone()
        self.assertEqual(row, ("failed", "completed", "old error"))


if __name__ == "__main__":
    unittest.main()
