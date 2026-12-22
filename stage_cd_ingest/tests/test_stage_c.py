from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from stage_cd_ingest.migrate_stage_c import migrate
from stage_cd_ingest.stage_c import (
    comment_external_id,
    matching_keywords,
    process_campaign,
    require_schema,
    select_campaigns,
)


class StageCTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "test.db"
        self.content = self.root / "Content"
        self.content.mkdir()

        conn = sqlite3.connect(self.db)
        conn.executescript(
            """
            CREATE TABLE campaigns_sync (
                campaign_id TEXT PRIMARY KEY,
                portal_id TEXT NOT NULL,
                name TEXT NOT NULL,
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
                scrape_status TEXT,
                scrape_output_file TEXT
            );
            CREATE TABLE metrics_v2 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                url TEXT NOT NULL,
                status TEXT NOT NULL,
                comment_count INTEGER,
                error TEXT
            );
            PRAGMA user_version = 1
            """
        )
        conn.execute(
            """
            INSERT INTO campaigns_sync (
                campaign_id, portal_id, name, url, keywords, expire_date,
                status, deleted_at, created_at, updated_at, total_comments_count,
                synced_at, removed_at, scrape_status, scrape_output_file
            ) VALUES (?, ?, ?, 'https://www.tiktok.com/@demo/video/1', ?, NULL,
                      'active', NULL, 'now', 'now', 114, 'now', NULL, 'completed', ?)
            """,
            (
                "campaign-1",
                "portal-1",
                "Colorless Nike",
                "nike, buy now",
                str(self.content / "portal-1" / "Colorless Nike.json"),
            ),
        )
        conn.commit()
        conn.close()

        self.assertEqual(migrate(self.db, apply=True), 0)
        self.campaign_file = self.content / "portal-1" / "Colorless Nike.json"
        self.campaign_file.parent.mkdir(parents=True, exist_ok=True)
        self.write_payload()

    def tearDown(self):
        self.temp.cleanup()

    def connect(self):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        return conn

    def write_payload(self):
        payload = {
            "run": {"total_comments": 3},
            "_campaign": {
                "campaign_id": "campaign-1",
                "portal_id": "portal-1",
                "name": "Colorless Nike",
                "video_id": "video-1",
                "public_count_at_scrape": 114,
            },
            "comments": [
                {
                    "comment_id": "comment-1",
                    "user_id": "user-1",
                    "username": "buyer_one",
                    "text": "Where can I buy Nike?",
                    "video_id": "video-1",
                },
                {
                    "comment_id": "comment-2",
                    "user_id": "user-2",
                    "username": "buyer_two",
                    "text": "I want to buy now",
                    "video_id": "video-1",
                },
                {
                    "comment_id": "comment-3",
                    "user_id": "user-3",
                    "username": "viewer",
                    "text": "Nice video",
                    "video_id": "video-1",
                },
            ],
        }
        self.campaign_file.write_text(
            json.dumps(payload), encoding="utf-8"
        )

    def campaign_row(self):
        conn = self.connect()
        try:
            return conn.execute(
                "SELECT * FROM campaigns_sync WHERE campaign_id = 'campaign-1'"
            ).fetchone()
        finally:
            conn.close()

    def test_identifies_each_matching_comment_once(self):
        conn = self.connect()
        try:
            require_schema(conn)
            result = process_campaign(
                conn, self.campaign_row(), self.content, dry_run=False
            )
            self.assertEqual(result["matching_comments"], 2)
            self.assertEqual(result["new_local_leads"], 2)
            rows = conn.execute(
                """
                SELECT external_id, tiktok_comment_id, matched_keyword, sync_status, deal_status
                  FROM comment_leads
                 ORDER BY tiktok_comment_id
                """
            ).fetchall()
            self.assertEqual(len(rows), 2)
            processed_ids = {
                row[0] for row in conn.execute(
                    "SELECT comment_id FROM ignore_list_comment_ids"
                ).fetchall()
            }
            self.assertEqual(processed_ids, {"comment-1", "comment-2"})
            first = next(row for row in rows if row["tiktok_comment_id"] == "comment-1")
            self.assertEqual(first["matched_keyword"], "nike")
            self.assertEqual(first["sync_status"], "pending")
            self.assertEqual(first["deal_status"], "pending")
            campaign = conn.execute(
                """
                SELECT stage_c_status, matching_comments_count, new_leads_count
                  FROM campaigns_sync WHERE campaign_id = 'campaign-1'
                """
            ).fetchone()
            self.assertEqual(campaign["stage_c_status"], "completed")
            self.assertEqual(campaign["matching_comments_count"], 2)
            self.assertEqual(campaign["new_leads_count"], 2)
        finally:
            conn.close()

    def test_ignore_list_failure_rolls_back_local_leads(self):
        conn = self.connect()
        try:
            with patch(
                "stage_cd_ingest.stage_c.record_processed_comment_ids",
                side_effect=RuntimeError("simulated Ignore List write failure"),
            ):
                with self.assertRaisesRegex(RuntimeError, "Ignore List write failure"):
                    process_campaign(conn, self.campaign_row(), self.content)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM comment_leads").fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM ignore_list_comment_ids").fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT stage_c_status FROM campaigns_sync WHERE campaign_id='campaign-1'"
                ).fetchone()[0],
                "pending",
            )
        finally:
            conn.close()

    def test_rerun_is_idempotent(self):
        conn = self.connect()
        try:
            row = self.campaign_row()
            first = process_campaign(conn, row, self.content)
            second = process_campaign(conn, row, self.content)
            self.assertEqual(first["new_local_leads"], 2)
            self.assertEqual(second["new_local_leads"], 0)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM comment_leads").fetchone()[0],
                2,
            )
        finally:
            conn.close()

    def test_dry_run_does_not_write(self):
        conn = self.connect()
        try:
            result = process_campaign(
                conn, self.campaign_row(), self.content, dry_run=True
            )
            self.assertEqual(result["matching_comments"], 2)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM comment_leads").fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT stage_c_status FROM campaigns_sync WHERE campaign_id='campaign-1'"
                ).fetchone()[0],
                "pending",
            )
        finally:
            conn.close()

    def test_inactive_campaign_is_not_queued(self):
        conn = self.connect()
        try:
            conn.execute(
                "UPDATE campaigns_sync SET status='expired' WHERE campaign_id='campaign-1'"
            )
            conn.commit()
            self.assertEqual(select_campaigns(conn), [])
        finally:
            conn.close()

    def test_campaign_identity_mismatch_is_rejected(self):
        payload = json.loads(self.campaign_file.read_text(encoding="utf-8"))
        payload["_campaign"]["campaign_id"] = "another-campaign"
        self.campaign_file.write_text(json.dumps(payload), encoding="utf-8")
        conn = self.connect()
        try:
            with self.assertRaisesRegex(ValueError, "identity mismatch"):
                process_campaign(conn, self.campaign_row(), self.content)
        finally:
            conn.close()

    def test_keyword_matching_uses_whole_word_and_phrase_boundaries(self):
        found = matching_keywords(
            "Show me somehow. HOW much does it cost? I want to buy now!",
            ["how", "buy now"],
        )
        self.assertEqual(found, ["how", "buy now"])

    def test_phrase_matching_accepts_newline_whitespace(self):
        found = matching_keywords("I want to BUY\nNOW please", ["buy now"])
        self.assertEqual(found, ["buy now"])

    def test_keyword_does_not_match_inside_larger_words(self):
        found = matching_keywords("show me somehow", ["how"])
        self.assertEqual(found, [])

    def test_external_identity_matches_existing_campaign_user_text_constraint(self):
        comment = {
            "comment_id": "tiktok-id-123",
            "username": "buyer",
            "text": "buy nike",
        }
        first = comment_external_id("campaign-1", comment)
        second = comment_external_id("campaign-1", {**comment, "comment_id": "another-id"})
        self.assertEqual(first, second)
        self.assertEqual(len(first), 32)


if __name__ == "__main__":
    unittest.main()
