from __future__ import annotations

import sqlite3
import unittest

from stage_a_comment_count.sync_campaign_content_files import load_campaigns


class ContentSyncActiveCampaignTests(unittest.TestCase):
    def test_only_active_non_deleted_non_removed_campaigns_get_content_files(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("""
            CREATE TABLE campaigns_sync (
                campaign_id TEXT, portal_id TEXT, name TEXT,
                status TEXT, deleted_at TEXT, removed_at TEXT
            )
        """)
        conn.executemany(
            "INSERT INTO campaigns_sync VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("active", "p1", "Active", "active", None, None),
                ("uppercase", "p1", "Uppercase", " ACTIVE ", None, None),
                ("expired", "p1", "Expired", "expired", None, None),
                ("blank", "p1", "Blank", None, None, None),
                ("deleted", "p1", "Deleted", "active", "2026-01-01", None),
                ("removed", "p1", "Removed", "active", None, "2026-01-01"),
            ],
        )
        try:
            campaigns = load_campaigns(conn)
            self.assertEqual(set(campaigns), {"active", "uppercase"})
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
