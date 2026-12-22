from __future__ import annotations

import unittest

from stage_b_scraper.reply_paginator import collect_reply_pages


class FakeAdapter:
    def __init__(self, batches):
        self.batches = list(batches)
        self.cursors = []

    def fetch_reply_page(self, *, parent_comment_id, cursor, token):
        self.cursors.append(cursor)
        if not self.batches:
            raise AssertionError("Unexpected additional reply request")
        return self.batches.pop(0)

    def is_comment_record(self, record):
        return isinstance(record, dict) and "cid" in record and "text" in record

    def has_minimum_content(self, record):
        return isinstance(record.get("text"), str) and bool(record["text"].strip())

    def has_comment_id(self, record):
        return record.get("cid") not in (None, "")


class ProductionReplyPaginationTests(unittest.TestCase):
    def collect(self, batches, **kwargs):
        adapter = FakeAdapter(batches)
        result = collect_reply_pages(
            adapter=adapter,
            token_provider=lambda: "fake-token",
            parent_comment_id="parent-1",
            **kwargs,
        )
        return result, adapter

    def test_has_more_false_with_records_continues(self):
        result, adapter = self.collect([
            {"comments": [{"cid": "r1", "text": "first"}], "has_more": False,
             "next_cursor": 20, "reported_total": 2},
            {"comments": [{"cid": "r2", "text": "second"}], "has_more": False,
             "next_cursor": 40, "reported_total": 2},
            {"comments": [], "has_more": False, "next_cursor": 40, "reported_total": 2},
        ])
        self.assertEqual(result["outcome"], "COMPLETE")
        self.assertEqual(result["records_received"], 2)
        self.assertEqual([x["cid"] for x in result["records"]], ["r1", "r2"])
        self.assertEqual(adapter.cursors, [0, 20, 40])

    def test_reported_total_high_water_survives_decrease(self):
        result, adapter = self.collect([
            {"comments": [], "has_more": False, "next_cursor": 20, "reported_total": 50},
            {"comments": [{"cid": "r1", "text": "one"}], "has_more": False,
             "next_cursor": 40, "reported_total": 30},
            {"comments": [], "has_more": False, "next_cursor": 60, "reported_total": 30},
            {"comments": [], "has_more": False, "next_cursor": 60, "reported_total": 30},
        ])
        self.assertEqual(result["outcome"], "COMPLETE")
        self.assertEqual(result["reported_total"], 50)
        self.assertEqual(adapter.cursors, [0, 20, 40])

    def test_nonempty_page_without_advancing_cursor_fails(self):
        result, _ = self.collect([
            {"comments": [{"cid": "r1", "text": "one"}], "has_more": False,
             "next_cursor": 0, "reported_total": 1},
        ])
        self.assertEqual(result["outcome"], "FAILED")
        self.assertIn("did not advance", result["error"])

    def test_nonempty_page_without_cursor_fails(self):
        result, _ = self.collect([
            {"comments": [{"cid": "r1", "text": "one"}], "has_more": False,
             "reported_total": 1},
        ])
        self.assertEqual(result["outcome"], "FAILED")
        self.assertIn("missing or invalid", result["error"])

    def test_invalid_reported_total_fails_closed(self):
        result, _ = self.collect([
            {"comments": [], "has_more": False, "next_cursor": 20,
             "reported_total": "unknown"},
        ])
        self.assertEqual(result["outcome"], "FAILED")
        self.assertIn("invalid reported total", result["error"])

    def test_repeated_cursor_fails(self):
        result, adapter = self.collect([
            {"comments": [], "has_more": True, "next_cursor": 20, "reported_total": 50},
            {"comments": [], "has_more": True, "next_cursor": 20, "reported_total": 50},
        ])
        self.assertEqual(result["outcome"], "FAILED")
        self.assertIn("repeated a cursor", result["error"])
        self.assertEqual(adapter.cursors, [0, 20])

    def test_deadline_defers_before_request(self):
        result, adapter = self.collect(
            [{"comments": [], "has_more": False, "next_cursor": 0, "reported_total": 0}],
            deadline_check=lambda: False,
        )
        self.assertEqual(result["outcome"], "DEFERRED")
        self.assertEqual(result["pages_requested"], 0)
        self.assertEqual(adapter.cursors, [])

    def test_malformed_records_are_quarantined_and_counted(self):
        quarantined = []
        result, _ = self.collect(
            [{"comments": [None, {"cid": "r1", "text": "valid"}],
              "has_more": False, "next_cursor": 20, "reported_total": 2},
             {"comments": [], "has_more": False, "next_cursor": 20, "reported_total": 2}],
            on_malformed=lambda record, reason: quarantined.append((record, reason)),
        )
        self.assertEqual(result["outcome"], "COMPLETE")
        self.assertEqual(result["malformed_records"], 1)
        self.assertEqual(len(quarantined), 1)
        self.assertEqual([x["cid"] for x in result["records"]], ["r1"])


if __name__ == "__main__":
    unittest.main()
