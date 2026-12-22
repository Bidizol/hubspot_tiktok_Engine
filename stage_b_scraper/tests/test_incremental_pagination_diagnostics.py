from __future__ import annotations

import unittest

from stage_b_scraper.incremental_pagination_diagnostics import (
    evaluate_incremental_pagination_order,
)


class IncrementalPaginationDiagnosticsTests(unittest.TestCase):
    def test_new_matching_top_level_record_after_known_id_is_unsafe(self):
        result = evaluate_incremental_pagination_order(
            [
                {"comment_id": "old", "text": "price?", "is_reply": False},
                {"comment_id": "new", "text": "how much?", "is_reply": False},
            ],
            2,
            ["price", "how much"],
            {"old"},
        )
        self.assertEqual(result["overall_observed_order"], "unsafe")
        self.assertEqual(
            result["top_level"]["new_matching_after_first_known"], 1
        )
        self.assertFalse(result["early_stop_enabled"])

    def test_new_matching_records_before_known_boundary_are_candidate_only(self):
        result = evaluate_incremental_pagination_order(
            [
                {"comment_id": "new", "text": "price?", "is_reply": False},
                {"comment_id": "old", "text": "price?", "is_reply": False},
            ],
            2,
            ["price"],
            {"old"},
        )
        self.assertEqual(
            result["top_level"]["status"],
            "candidate_safe_for_observed_run_only",
        )
        self.assertEqual(result["overall_observed_order"], "candidate_safe_for_observed_run_only")
        self.assertEqual(
            result["decision"],
            "OBSERVED_RUN_CANDIDATE_ONLY_MORE_LIVE_RUNS_REQUIRED",
        )
        self.assertFalse(result["early_stop_enabled"])

    def test_missing_id_matching_record_after_known_boundary_is_unsafe(self):
        result = evaluate_incremental_pagination_order(
            [
                {"comment_id": "old", "text": "price?"},
                {"comment_id": None, "text": "price please"},
            ],
            2,
            ["price"],
            {"old"},
        )
        self.assertEqual(result["overall_observed_order"], "unsafe")
        self.assertEqual(result["top_level"]["missing_ids_after_first_known"], 1)

    def test_nonmatching_records_after_known_boundary_do_not_count_as_new_matches(self):
        result = evaluate_incremental_pagination_order(
            [
                {"comment_id": "old", "text": "price?"},
                {"comment_id": "other", "text": "nice video"},
            ],
            2,
            ["price"],
            {"old"},
        )
        self.assertEqual(
            result["top_level"]["status"],
            "candidate_safe_for_observed_run_only",
        )

    def test_reply_order_is_checked_independently_per_parent(self):
        result = evaluate_incremental_pagination_order(
            [
                {"comment_id": "top-old", "text": "price?", "is_reply": False},
                {
                    "comment_id": "reply-old",
                    "parent_comment_id": "parent-1",
                    "is_reply": True,
                    "text": "price?",
                },
                {
                    "comment_id": "reply-new",
                    "parent_comment_id": "parent-1",
                    "is_reply": True,
                    "text": "how much?",
                },
                {
                    "comment_id": "reply-new-2",
                    "parent_comment_id": "parent-2",
                    "is_reply": True,
                    "text": "price?",
                },
            ],
            1,
            ["price", "how much"],
            {"top-old", "reply-old"},
        )
        self.assertEqual(result["overall_observed_order"], "unsafe")
        self.assertEqual(result["reply_parent_groups"], 2)
        self.assertEqual(result["reply_parents_with_new_matches_after_known"], 1)
        self.assertEqual(result["reply_parents_without_known_boundary"], 1)

    def test_unscoped_reply_records_prevent_sufficient_evidence(self):
        result = evaluate_incremental_pagination_order(
            [
                {"comment_id": "top-old", "text": "price?", "is_reply": False},
                {"comment_id": "reply-1", "text": "price?", "is_reply": True},
            ],
            1,
            ["price"],
            {"top-old", "reply-1"},
        )
        self.assertEqual(result["overall_observed_order"], "insufficient_evidence")
        self.assertEqual(result["unscoped_reply_records"], 1)

    def test_invalid_top_level_boundary_is_rejected(self):
        with self.assertRaises(ValueError):
            evaluate_incremental_pagination_order([], 1, ["price"], set())


if __name__ == "__main__":
    unittest.main()
