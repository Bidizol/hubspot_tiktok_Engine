"""Database-backed tests for the complete Stage A scraper write path.

These tests run main() against temporary SQLite databases and mock TikTok HTTP
responses. They never access the production database or make network requests.
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import scrape_from_sync as scraper


class ScraperDatabaseIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "stage_a_test.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript("""
            CREATE TABLE campaigns_sync (
                campaign_id TEXT PRIMARY KEY,
                portal_id TEXT,
                name TEXT,
                url TEXT,
                status TEXT,
                deleted_at TEXT,
                removed_at TEXT,
                total_comments_count INTEGER,
                total_likes_count INTEGER,
                total_shared_count INTEGER,
                total_saved_count INTEGER,
                previous_total_comments_count INTEGER,
                comment_count_change INTEGER NOT NULL DEFAULT 0,
                scrape_status TEXT NOT NULL DEFAULT 'idle',
                last_scraped_public_count INTEGER,
                scrape_error TEXT
            );

            CREATE TABLE metrics_v2 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT,
                url TEXT,
                status TEXT,
                comment_count INTEGER,
                error TEXT,
                portal_id TEXT,
                campaign_id TEXT,
                like_count INTEGER,
                shared_count INTEGER,
                saved_count INTEGER
            );

            CREATE TABLE campaign_changes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT,
                portal_id TEXT,
                field TEXT,
                old_value TEXT,
                new_value TEXT,
                detected_at TEXT,
                emailed_at TEXT
            );
        """)
        conn.execute("""
            INSERT INTO campaigns_sync (
                campaign_id, portal_id, name, url, status,
                total_comments_count, total_likes_count,
                total_shared_count, total_saved_count, scrape_status
            ) VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)
        """, (
            "campaign-1", "portal-1", "Test campaign",
            "https://tiktok.test/video/1", 100, 10, 20, 30, "idle",
        ))
        conn.commit()
        conn.close()

    def tearDown(self):
        self.temp_dir.cleanup()

    @staticmethod
    def _response(stats_v2, stats=None, status_code=200):
        item = {"statsV2": stats_v2, "stats": stats or {}}
        payload = {
            "__DEFAULT_SCOPE__": {
                "webapp.video-detail": {"itemInfo": {"itemStruct": item}}
            }
        }
        html = (
            '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" '
            'type="application/json">' + json.dumps(payload) + '</script>'
        )
        return Mock(status_code=status_code, text=html)

    def _run_scraper(self, response):
        session = Mock()
        session.get.return_value = response
        argv = [
            "scrape_from_sync.py", "--db", self.db_path,
            "--sleep-min", "0", "--sleep-max", "0",
        ]
        with (
            patch.object(sys, "argv", argv),
            patch.object(scraper.requests, "Session", return_value=session),
            patch.object(scraper.time, "sleep"),
        ):
            scraper.main()
        session.close.assert_called_once()

    def _campaign(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM campaigns_sync WHERE campaign_id='campaign-1'"
        ).fetchone()
        conn.close()
        return row

    def _metric_observations(self):
        conn = sqlite3.connect(self.db_path)
        rows = conn.execute("""
            SELECT status, comment_count, error, like_count, shared_count, saved_count
              FROM metrics_v2 ORDER BY id
        """).fetchall()
        conn.close()
        return rows

    def test_success_writes_all_metrics_and_queues_comment_increase(self):
        self._run_scraper(self._response({
            "commentCount": "101",
            "diggCount": "11",
            "shareCount": "22",
            "collectCount": "33",
        }))

        campaign = self._campaign()
        self.assertEqual(campaign["total_comments_count"], 101)
        self.assertEqual(campaign["previous_total_comments_count"], 100)
        self.assertEqual(campaign["comment_count_change"], 1)
        self.assertEqual(campaign["scrape_status"], "pending")
        self.assertEqual(campaign["total_likes_count"], 11)
        self.assertEqual(campaign["total_shared_count"], 22)
        self.assertEqual(campaign["total_saved_count"], 33)
        self.assertEqual(self._metric_observations(), [
            ("ok", 101, None, 11, 22, 33)
        ])

    def test_missing_any_snapshot_value_rejects_entire_observation(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("""
            UPDATE campaigns_sync SET scrape_status='pending',
                comment_count_change=4 WHERE campaign_id='campaign-1'
        """)
        conn.commit()
        conn.close()

        self._run_scraper(self._response({
            "commentCount": "101", "diggCount": "11",
            "shareCount": "22"
        }))

        campaign = self._campaign()
        self.assertEqual(campaign["total_comments_count"], 100)
        self.assertEqual(campaign["total_likes_count"], 10)
        self.assertEqual(campaign["total_shared_count"], 20)
        self.assertEqual(campaign["total_saved_count"], 30)
        self.assertEqual(campaign["scrape_status"], "pending")
        self.assertEqual(campaign["comment_count_change"], 4)
        observations = self._metric_observations()
        self.assertEqual(len(observations), 1)
        self.assertEqual(observations[0][0], "fail")
        self.assertEqual(
            observations[0][2], "PUBLIC_METRICS_INCOMPLETE:save_count"
        )
        self.assertEqual(observations[0][1], None)
        self.assertEqual(observations[0][3:], (None, None, None))

    def test_engagement_only_change_replaces_all_four_without_changing_stage_b_state(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("""
            UPDATE campaigns_sync
               SET previous_total_comments_count=99,
                   comment_count_change=7,
                   scrape_status='pending'
             WHERE campaign_id='campaign-1'
        """)
        conn.commit()
        conn.close()

        # Comments are unchanged; only likes change. The four-value snapshot
        # must still be replaced as a single group, without re-queuing Stage B.
        self._run_scraper(self._response({
            "commentCount": "100",
            "diggCount": "11",
            "shareCount": "20",
            "collectCount": "30",
        }))

        campaign = self._campaign()
        self.assertEqual((
            campaign["total_comments_count"],
            campaign["total_likes_count"],
            campaign["total_shared_count"],
            campaign["total_saved_count"],
        ), (100, 11, 20, 30))
        self.assertEqual(campaign["previous_total_comments_count"], 99)
        self.assertEqual(campaign["comment_count_change"], 7)
        self.assertEqual(campaign["scrape_status"], "pending")
        self.assertEqual(self._metric_observations(), [
            ("ok", 100, None, 11, 20, 30)
        ])

    def test_unchanged_four_value_snapshot_does_not_update_campaign_row(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("""
            CREATE TABLE campaign_update_audit (updates INTEGER NOT NULL)
        """)
        conn.execute("INSERT INTO campaign_update_audit VALUES (0)")
        conn.execute("""
            CREATE TRIGGER count_campaign_updates
            AFTER UPDATE ON campaigns_sync
            BEGIN
                UPDATE campaign_update_audit
                   SET updates = updates + 1;
            END;
        """)
        conn.commit()
        conn.close()

        self._run_scraper(self._response({
            "commentCount": "100",
            "diggCount": "10",
            "shareCount": "20",
            "collectCount": "30",
        }))

        conn = sqlite3.connect(self.db_path)
        update_count = conn.execute(
            "SELECT updates FROM campaign_update_audit"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(update_count, 0)

    def test_failed_request_does_not_change_stored_counts_or_engagement(self):
        self._run_scraper(self._response({}, status_code=500))

        campaign = self._campaign()
        self.assertEqual(campaign["total_comments_count"], 100)
        self.assertEqual(campaign["total_likes_count"], 10)
        self.assertEqual(campaign["total_shared_count"], 20)
        self.assertEqual(campaign["total_saved_count"], 30)
        self.assertEqual(self._metric_observations(), [
            ("fail", None, "HTTP_500", None, None, None)
        ])


if __name__ == "__main__":
    unittest.main()
