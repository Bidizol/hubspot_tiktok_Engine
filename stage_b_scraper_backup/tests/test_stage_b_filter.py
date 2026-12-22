from __future__ import annotations

import sqlite3
import unittest

from ignore_list_store import load_processed_comment_ids, record_processed_comment_ids
from keyword_matching import matching_keywords
from stage_b_scraper.run_stage_b_from_sqlite import filter_new_matching_comments


class ProductionStageBFilterTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("""
            CREATE TABLE ignore_list_scopes (
                portal_id TEXT NOT NULL,
                campaign_id TEXT NOT NULL,
                video_id TEXT NOT NULL,
                keyword_json TEXT NOT NULL,
                updated_at_utc TEXT,
                PRIMARY KEY (portal_id, campaign_id, video_id, keyword_json)
            )
        """)
        self.conn.execute("""
            CREATE TABLE ignore_list_comment_ids (
                portal_id TEXT NOT NULL,
                campaign_id TEXT NOT NULL,
                video_id TEXT NOT NULL,
                keyword_json TEXT NOT NULL,
                comment_id TEXT NOT NULL,
                first_seen_at_utc TEXT NOT NULL,
                PRIMARY KEY (portal_id, campaign_id, video_id, keyword_json, comment_id),
                FOREIGN KEY (portal_id, campaign_id, video_id, keyword_json)
                    REFERENCES ignore_list_scopes(portal_id, campaign_id, video_id, keyword_json)
            )
        """)
        self.conn.execute("PRAGMA foreign_keys=ON")

    def tearDown(self):
        self.conn.close()

    def test_filters_unmatched_and_previously_processed_but_keeps_new_matches(self):
        record_processed_comment_ids(
            self.conn, "portal-1", "campaign-1", "video-1",
            ["price", "how much"], ["old-1"], now_utc="now"
        )
        ignored = load_processed_comment_ids(
            self.conn, "portal-1", "campaign-1", "video-1", ["price", "how much"]
        )
        comments = [
            {"comment_id": "old-1", "text": "What is the price?", "video_id": "video-1"},
            {"comment_id": "new-1", "text": "What is the price?", "video_id": "video-1"},
            {"comment_id": "other", "text": "Nice video", "video_id": "video-1"},
        ]
        kept, stats = filter_new_matching_comments(
            comments, ["price", "how much"], ignored
        )
        self.assertEqual([item["comment_id"] for item in kept], ["new-1"])
        self.assertEqual(stats["already_processed_excluded"], 1)
        self.assertEqual(stats["keyword_unmatched_excluded"], 1)

    def test_same_run_duplicate_ids_are_preserved(self):
        comments = [
            {"comment_id": "same", "text": "price please", "video_id": "video-1"},
            {"comment_id": "same", "text": "price please", "video_id": "video-1"},
        ]
        kept, stats = filter_new_matching_comments(comments, ["price"], set())
        self.assertEqual(len(kept), 2)
        self.assertEqual(stats["new_matching_records_retained"], 2)

    def test_missing_id_match_is_retained_and_reported(self):
        kept, stats = filter_new_matching_comments(
            [{"comment_id": None, "text": "how much?", "video_id": "video-1"}],
            ["how much"],
            set(),
        )
        self.assertEqual(len(kept), 1)
        self.assertEqual(stats["matching_comments_missing_id"], 1)

    def test_keyword_scope_isolated_by_exact_keyword_list(self):
        record_processed_comment_ids(
            self.conn, "portal-1", "campaign-1", "video-1",
            ["price"], ["known"], now_utc="now"
        )
        self.assertEqual(
            load_processed_comment_ids(self.conn, "portal-1", "campaign-1", "video-1", ["price"]),
            {"known"},
        )
        self.assertEqual(
            load_processed_comment_ids(self.conn, "portal-1", "campaign-1", "video-1", ["how much"]),
            set(),
        )

    def test_same_video_and_keywords_are_isolated_between_portals(self):
        record_processed_comment_ids(
            self.conn, "portal-1", "campaign-1", "video-1",
            ["price"], ["tenant-one-id"], now_utc="now"
        )
        self.assertEqual(
            load_processed_comment_ids(
                self.conn, "portal-2", "campaign-2", "video-1", ["price"]
            ),
            set(),
        )

    def test_empty_keywords_are_rejected(self):
        with self.assertRaises(ValueError):
            filter_new_matching_comments([], [], set())

    def test_matching_uses_normalized_literal_substrings(self):
        cases = [
            ("price", "surprisingpricepoint", ["price"]),
            ("how much", "HOW   MUCH does it cost?", ["how much"]),
            ("price?", "What is the price?", ["price?"]),
            ("😂", "This is funny 😂😂", ["😂"]),
            ("price", "ＰＲＩＣＥ please", ["price"]),
        ]
        for keyword, comment, expected in cases:
            with self.subTest(keyword=keyword, comment=comment):
                self.assertEqual(matching_keywords(comment, [keyword]), expected)

    def test_matching_preserves_configured_keyword_text(self):
        self.assertEqual(
            matching_keywords("I LOVE this", ["i love"]),
            ["i love"],
        )

    def test_matching_does_not_treat_keyword_as_regex(self):
        self.assertEqual(matching_keywords("price please", ["pr.ce"]), [])
        self.assertEqual(matching_keywords("pr.ce please", ["pr.ce"]), ["pr.ce"])


if __name__ == "__main__":
    unittest.main()
