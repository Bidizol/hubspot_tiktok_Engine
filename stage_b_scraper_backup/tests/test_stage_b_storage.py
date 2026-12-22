"""Tests for Stage B's single authoritative campaign JSON storage."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "stage_b_scraper"))

import run_stage_b_from_sqlite as stage_b


class CampaignJsonStorageTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.content_root = Path(self.tempdir.name) / "Content"
        self.campaign = {
            "campaign_id": "campaign-123",
            "portal_id": "portal-456",
            "name": "Storage Test",
        }
        self.output = self.content_root / "portal-456" / "Storage Test.json"
        self.output.parent.mkdir(parents=True)
        self.output.write_text("", encoding="utf-8")
        self.content_patch = patch.object(stage_b, "CONTENT_DIR", self.content_root)
        self.content_patch.start()
        self.addCleanup(self.content_patch.stop)

    def test_in_memory_results_replace_the_single_campaign_file(self):
        comments = [
            {
                "video_id": "123456789",
                "comment_id": "comment-1",
                "text": "interested",
                "raw_record": {"cid": "comment-1", "text": "interested"},
            }
        ]
        path, count = stage_b.persist_campaign_json(
            {"comments": comments}, self.campaign, "123456789", 41
        )

        self.assertEqual(path, str(self.output))
        self.assertEqual(count, 1)
        saved = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertEqual(saved["comments"], comments)
        metadata = saved["_campaign"]
        self.assertEqual(metadata["campaign_id"], "campaign-123")
        self.assertEqual(metadata["portal_id"], "portal-456")
        self.assertEqual(metadata["name"], "Storage Test")
        self.assertEqual(metadata["video_id"], "123456789")
        self.assertEqual(metadata["public_count_at_scrape"], 41)
        self.assertTrue(metadata["scraped_at_utc"])
        self.assertEqual(sorted(p.name for p in self.output.parent.iterdir()), ["Storage Test.json"])


    def test_standalone_match_is_converted_to_stage_c_comment_contract(self):
        match = {
            "normalized": {
                "platform": "tiktok",
                "video_id": "123456789",
                "comment_id": "comment-1",
                "username": "example_user",
                "user_id": "user-1",
                "text": "How much?",
                "source_payload": {},
            },
            "comment_id": "comment-1",
            "text": "How much?",
            "matched_keywords": ["how much"],
            "source_type": "reply",
            "event_sequence": 7,
            "raw_record": {"cid": "comment-1", "text": "How much?"},
        }

        converted = stage_b._stage_c_comment(match, "123456789")

        self.assertEqual(converted["video_id"], "123456789")
        self.assertEqual(converted["comment_id"], "comment-1")
        self.assertEqual(converted["text"], "How much?")
        self.assertEqual(converted["username"], "example_user")
        self.assertEqual(converted["user_id"], "user-1")
        self.assertEqual(converted["matched_keywords"], ["how much"])
        self.assertEqual(converted["source_type"], "reply")
        self.assertEqual(converted["parent_comment_id"], None)
        self.assertEqual(converted["raw_record"]["cid"], "comment-1")

    def test_mismatched_video_id_does_not_replace_existing_file(self):
        original = {"_campaign": {
            "campaign_id": "campaign-123",
            "portal_id": "portal-456",
            "name": "Storage Test",
        }, "comments": []}
        self.output.write_text(json.dumps(original), encoding="utf-8")

        with self.assertRaises(ValueError):
            stage_b.persist_campaign_json(
                {"comments": [{"video_id": "999999"}]},
                self.campaign,
                "123456789",
                41,
            )

        self.assertEqual(json.loads(self.output.read_text(encoding="utf-8")), original)

    def test_existing_file_owned_by_another_campaign_is_preserved(self):
        original = {"_campaign": {
            "campaign_id": "other-campaign",
            "portal_id": "portal-456",
            "name": "Storage Test",
        }, "comments": []}
        self.output.write_text(json.dumps(original), encoding="utf-8")

        with self.assertRaises(RuntimeError):
            stage_b.persist_campaign_json(
                {"comments": []}, self.campaign, "123456789", 41
            )

        self.assertEqual(json.loads(self.output.read_text(encoding="utf-8")), original)


if __name__ == "__main__":
    unittest.main()
