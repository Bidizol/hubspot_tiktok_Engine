"""Regression tests for the weekend Stage B raw collection mode."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRAPER_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRAPER_DIR))

from comment_paginator import CommentPaginator, PaginatorOutcome
from output_writer import write_run_outputs
from platform_adapters import TikTokAdapter


class WeekendRawCollectionTests(unittest.TestCase):
    def test_paginator_retains_duplicate_and_unrecognised_items(self):
        records = [
            {"cid": "same", "text": "duplicate"},
            {"cid": "same", "text": "duplicate"},
            {"text": ""},
            {"unrecognised": "payload"},
            "non-object payload",
        ]
        pages = [
            {"comments": records, "has_more": False, "next_cursor": 0},
            {"comments": [], "has_more": False, "next_cursor": 0},
            {"comments": [], "has_more": False, "next_cursor": 0},
        ]
        adapter = TikTokAdapter(transport=object(), video_id="123456", run_id="raw-test")
        adapter.fetch_page = lambda **kwargs: pages.pop(0)

        paginator = CommentPaginator(
            video_id="123456",
            run_id="raw-test",
            max_batches=10,
            max_comments=20,
            elapsed_timeout_seconds=10,
            terminal_confirmation_attempts=1,
            terminal_confirmation_interval_seconds=1,
            adapter=adapter,
            raw_collection=True,
        )
        retained = []
        # Keep the production-positive interval valid without slowing this unit test.
        with patch("comment_paginator.time.sleep"):
            result = paginator.run(
                mstoken="test-token",
                on_comment=lambda item: retained.append(item) or True,
            )

        self.assertEqual(result.outcome, PaginatorOutcome.COMPLETE)
        self.assertEqual(retained, records)
        self.assertEqual(result.metadata.records_returned, len(records))
        self.assertEqual(result.metadata.duplicate_comments, 0)
        self.assertEqual(result.metadata.malformed_rejected, 0)

    def test_output_writer_preserves_original_raw_payload(self):
        raw_payload = {"cid": "7", "text": "", "extra": {"flag": True}}
        comment = {
            "platform": "tiktok",
            "video_id": "123456",
            "comment_id": "7",
            "text": "",
            "raw_record": raw_payload,
            "raw_collection_record": True,
        }
        with tempfile.TemporaryDirectory() as directory:
            outputs = write_run_outputs(
                [{
                    "video_id": "123456",
                    "status": "completed",
                    "collection_mode": "raw_no_dedupe",
                    "raw_records_retained": 1,
                    "comments": [comment],
                }],
                Path(directory),
                run_id="raw-payload-test",
            )
            with open(outputs["json_path"], encoding="utf-8") as stream:
                exported = json.load(stream)
            with open(outputs["summary_path"], encoding="utf-8") as stream:
                summary = json.load(stream)
        self.assertEqual(exported["comments"][0]["raw_record"], raw_payload)
        self.assertEqual(summary["total_raw_records_retained"], 1)
        self.assertEqual(summary["collection_modes"], ["raw_no_dedupe"])


if __name__ == "__main__":
    unittest.main()
