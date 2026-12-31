"""Unit tests for Stage A public-metric parsing and campaign selection."""
import json
import os
import sqlite3
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import scrape_from_sync as scraper


class PublicMetricParsingTests(unittest.TestCase):
    def _response(self, item, status_code=200):
        payload = {"__DEFAULT_SCOPE__": {"webapp.video-detail": {
            "itemInfo": {"itemStruct": item}
        }}}
        html = (
            '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" '
            'type="application/json">' + json.dumps(payload) + '</script>'
        )
        return Mock(status_code=status_code, text=html)

    def test_stats_v2_is_preferred_and_missing_fields_fall_back_per_key(self):
        session = Mock()
        session.get.return_value = self._response({
            "statsV2": {"commentCount": "120", "diggCount": "bad"},
            "stats": {"commentCount": "99", "diggCount": "42",
                      "shareCount": "7", "collectCount": "3"},
        })
        metrics, error = scraper.fetch_public_metrics(session, "https://tiktok.test/video")
        self.assertIsNone(error)
        self.assertEqual(metrics, {
            "comment_count": 120, "like_count": 42,
            "share_count": 7, "save_count": 3,
        })

    def test_any_missing_metric_rejects_the_complete_snapshot(self):
        complete = {
            "commentCount": "5", "diggCount": "6",
            "shareCount": "7", "collectCount": "8",
        }
        for missing_key in complete:
            with self.subTest(missing_key=missing_key):
                stats = dict(complete)
                del stats[missing_key]
                session = Mock()
                session.get.return_value = self._response({"statsV2": stats, "stats": {}})
                metrics, error = scraper.fetch_public_metrics(
                    session, "https://tiktok.test/video"
                )
                self.assertIsNone(metrics)
                self.assertTrue(error.startswith("PUBLIC_METRICS_INCOMPLETE:"))
                self.assertIn(missing_key, error)

    def test_any_invalid_metric_rejects_the_complete_snapshot(self):
        stats = {
            "commentCount": "5", "diggCount": "invalid",
            "shareCount": "7", "collectCount": "8",
        }
        session = Mock()
        session.get.return_value = self._response({"statsV2": stats, "stats": {}})
        metrics, error = scraper.fetch_public_metrics(session, "https://tiktok.test/video")
        self.assertIsNone(metrics)
        self.assertEqual(error, "PUBLIC_METRICS_INCOMPLETE:like_count")

    def test_negative_or_invalid_counts_are_rejected(self):
        self.assertIsNone(scraper._parse_nonnegative_count(-1))
        self.assertIsNone(scraper._parse_nonnegative_count("invalid"))
        self.assertEqual(scraper._parse_nonnegative_count("0"), 0)


class CampaignSelectionTests(unittest.TestCase):
    def test_only_active_not_removed_not_deleted_campaigns_are_selected(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("""CREATE TABLE campaigns_sync (
            campaign_id TEXT, portal_id TEXT, name TEXT, url TEXT,
            total_comments_count INTEGER, status TEXT,
            removed_at TEXT, deleted_at TEXT
        )""")
        rows = [
            ("active", "p1", "active", "u1", 1, "active", None, None),
            ("inactive", "p1", "inactive", "u2", 1, "expired", None, None),
            ("removed", "p1", "removed", "u3", 1, "active", "x", None),
            ("deleted", "p1", "deleted", "u4", 1, "active", None, "x"),
        ]
        conn.executemany("INSERT INTO campaigns_sync VALUES (?,?,?,?,?,?,?,?)", rows)
        selected = scraper.load_targets(conn)
        self.assertEqual([row["campaign_id"] for row in selected], ["active"])
        conn.close()


class CommentCountChangeTests(unittest.TestCase):
    def test_initial_count_does_not_queue_stage_b(self):
        self.assertEqual(scraper.classify_comment_count_change(None, 10), (None, 0, "idle"))

    def test_increase_queues_stage_b(self):
        self.assertEqual(scraper.classify_comment_count_change(10, 12), (10, 2, "pending"))

    def test_decrease_does_not_queue_stage_b(self):
        self.assertEqual(scraper.classify_comment_count_change(12, 10), (12, -2, "not_required"))

    def test_unchanged_count_does_not_change_stage_b_state(self):
        self.assertEqual(scraper.classify_comment_count_change(10, 10), (10, 0, "unchanged"))



class StatusTransitionAlertTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("""
            CREATE TABLE metrics_v2 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT,
                status TEXT
            )
        """)
        self.conn.execute("""
            CREATE TABLE campaign_changes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT,
                portal_id TEXT,
                field TEXT,
                old_value TEXT,
                new_value TEXT,
                detected_at TEXT,
                emailed_at TEXT
            )
        """)
        self.campaign_id = "campaign-alert-test"

    def tearDown(self):
        self.conn.close()

    def _record_observation(self, status, timestamp):
        previous = self.conn.execute(
            "SELECT status FROM metrics_v2 WHERE campaign_id=? ORDER BY id DESC LIMIT 1",
            (self.campaign_id,),
        ).fetchone()
        previous_status = previous[0] if previous else None
        scraper.log_status_transition(
            self.conn, self.campaign_id, "portal-test",
            previous_status, status, timestamp,
        )
        self.conn.execute(
            "INSERT INTO metrics_v2 (campaign_id, status) VALUES (?, ?)",
            (self.campaign_id, status),
        )
        self.conn.commit()

    def _events(self):
        return [
            row[0] for row in self.conn.execute(
                "SELECT field FROM campaign_changes WHERE campaign_id=? ORDER BY id",
                (self.campaign_id,),
            )
        ]

    def test_first_failure_does_not_create_loss_alert(self):
        self._record_observation("fail", "t1")
        self.assertEqual(self._events(), [])

    def test_second_consecutive_failure_does_not_create_loss_alert(self):
        self._record_observation("fail", "t1")
        self._record_observation("fail", "t2")
        self.assertEqual(self._events(), [])

    def test_third_consecutive_failure_creates_one_loss_alert(self):
        for timestamp in ("t1", "t2", "t3"):
            self._record_observation("fail", timestamp)
        self.assertEqual(self._events(), ["video_lost"])

    def test_recovery_after_three_failures_creates_one_recovery_alert(self):
        for timestamp in ("t1", "t2", "t3"):
            self._record_observation("fail", timestamp)
        self._record_observation("ok", "t4")
        self.assertEqual(self._events(), ["video_lost", "video_recovered"])

    def test_additional_failures_during_same_outage_do_not_duplicate_alert(self):
        for timestamp in ("t1", "t2", "t3", "t4", "t5"):
            self._record_observation("fail", timestamp)
        self.assertEqual(self._events(), ["video_lost"])


if __name__ == "__main__":
    unittest.main()
