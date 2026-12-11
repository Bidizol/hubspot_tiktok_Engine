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

    def test_missing_optional_engagement_values_remain_none(self):
        session = Mock()
        session.get.return_value = self._response({
            "statsV2": {"commentCount": "5"}, "stats": {}
        })
        metrics, error = scraper.fetch_public_metrics(session, "https://tiktok.test/video")
        self.assertIsNone(error)
        self.assertEqual(metrics["comment_count"], 5)
        self.assertIsNone(metrics["like_count"])
        self.assertIsNone(metrics["share_count"])
        self.assertIsNone(metrics["save_count"])

    def test_comment_count_is_required(self):
        session = Mock()
        session.get.return_value = self._response({"statsV2": {}, "stats": {}})
        metrics, error = scraper.fetch_public_metrics(session, "https://tiktok.test/video")
        self.assertIsNone(metrics)
        self.assertEqual(error, "COMMENT_COUNT_MISSING_OR_INVALID")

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


if __name__ == "__main__":
    unittest.main()
