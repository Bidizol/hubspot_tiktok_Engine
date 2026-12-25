"""Unit tests for reply-pagination metadata and parent-job scheduling."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from run_mercedes_keyword_test import parse_has_more, should_schedule_reply_parent


class ReplyPaginationMetadataTests(unittest.TestCase):
    def test_parse_has_more_accepts_explicit_supported_values(self):
        cases = [
            (True, True), (False, False), (1, True), (0, False),
            ("1", True), ("0", False), ("true", True), ("TRUE", True),
            (" True ", True), ("false", False), ("FALSE", False),
            (" False ", False),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertIs(parse_has_more(value), expected)

    def test_parse_has_more_rejects_missing_or_invalid_values(self):
        for value in (None, "", " ", "yes", "no", 2, -1, 1.0, [], {}):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "invalid has_more"):
                    parse_has_more(value)

    def test_reply_parent_is_scheduled_once_while_running_or_after_success(self):
        states = {}
        self.assertTrue(should_schedule_reply_parent("parent-123", states))
        self.assertEqual(states, {"parent-123": "scheduled"})
        self.assertFalse(should_schedule_reply_parent("parent-123", states))

        states["parent-123"] = "complete"
        self.assertFalse(should_schedule_reply_parent(" parent-123 ", states))

    def test_failed_reply_parent_can_be_retried(self):
        states = {"parent-123": "scheduled"}
        states.pop("parent-123")
        self.assertTrue(should_schedule_reply_parent("parent-123", states))
        self.assertEqual(states, {"parent-123": "scheduled"})

    def test_reply_parent_without_id_is_not_scheduled(self):
        for value in (None, "", "   "):
            with self.subTest(value=value):
                self.assertFalse(should_schedule_reply_parent(value, {}))


if __name__ == "__main__":
    unittest.main()
