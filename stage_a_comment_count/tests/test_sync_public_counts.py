"""Tests for the Stage A Supabase public-count batch publisher."""
import os
import sqlite3
import tempfile
import unittest
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import sync_public_counts as publisher


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "publisher.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute("""CREATE TABLE campaigns_sync (
            campaign_id TEXT, portal_id TEXT, total_comments_count INTEGER,
            total_likes_count INTEGER, total_shared_count INTEGER,
            total_saved_count INTEGER, status TEXT, removed_at TEXT,
            deleted_at TEXT
        )""")
        conn.executemany("INSERT INTO campaigns_sync VALUES (?,?,?,?,?,?,?,?,?)", [
            ("active", "p1", 20, 30, 40, 50, "active", None, None),
            ("expired", "p1", 21, 31, 41, 51, "expired", None, None),
            ("removed", "p1", 22, 32, 42, 52, "active", "x", None),
            ("deleted", "p1", 23, 33, 43, 53, "active", None, "x"),
            ("missing-count", "p1", None, 34, 44, 54, "active", None, None),
        ])
        conn.commit()
        conn.close()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_only_active_non_removed_non_deleted_rows_are_loaded(self):
        rows = publisher.load_publish_rows(self.db_path)
        self.assertEqual([row["campaign_id"] for row in rows], ["active"])

    def test_payload_contains_complete_four_value_snapshot(self):
        rows = publisher.load_publish_rows(self.db_path)
        payload = publisher.build_payload(rows)
        self.assertEqual(payload, [{
            "campaign_id": "active", "total_comments_count": 20,
            "total_likes_count": 30, "total_shared_count": 40,
            "total_saved_count": 50,
        }])

    def test_payload_rejects_snapshot_with_missing_engagement_value(self):
        rows = [dict(row) for row in publisher.load_publish_rows(self.db_path)]
        rows[0]["total_shared_count"] = None
        with self.assertRaisesRegex(ValueError, "Incomplete or invalid"):
            publisher.build_payload(rows)


if __name__ == "__main__":
    unittest.main()
