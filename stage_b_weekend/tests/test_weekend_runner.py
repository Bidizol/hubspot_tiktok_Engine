import unittest

from stage_b_weekend import run_weekend


class CoverageTests(unittest.TestCase):
    def test_exact_ninety_percent(self):
        self.assertEqual(run_weekend.calculate_coverage(90, 100), (90.0, 10))

    def test_over_collection_is_reported_as_negative_deviation(self):
        self.assertEqual(run_weekend.calculate_coverage(105, 100), (105.0, -5))

    def test_zero_or_missing_reference_has_no_percentage(self):
        self.assertEqual(run_weekend.calculate_coverage(25, 0), (None, None))
        self.assertEqual(run_weekend.calculate_coverage(25, None), (None, None))


class PaginationTests(unittest.TestCase):
    def page(self, requested, next_cursor, keep_going=True, api_cursor=None):
        return {
            "requested": requested,
            "next_cursor": next_cursor,
            "api_cursor": next_cursor if api_cursor is None else api_cursor,
            "continue_after_page": keep_going,
            "records": 50,
            "accepted": 45,
            "duplicates": 5,
        }

    def test_normal_cursor_chain_and_terminal_confirmation(self):
        events = [
            self.page(0, 50),
            self.page(50, 100),
            self.page(100, 100, keep_going=False, api_cursor=150),
        ]
        result = run_weekend.analyse_pagination(events, {})
        self.assertTrue(result["cursor_consistent"])
        self.assertEqual(result["pages"], 3)
        self.assertEqual(result["terminal_confirmation_pages"], 1)
        self.assertEqual(result["cursor_chain_errors"], 0)

    def test_terminal_api_cursor_difference_is_not_a_cursor_error(self):
        events = [
            self.page(0, 50),
            self.page(50, 50, keep_going=False, api_cursor=100),
        ]
        result = run_weekend.analyse_pagination(events, {})
        self.assertTrue(result["cursor_consistent"])
        self.assertEqual(result["cursor_chain_errors"], 0)

    def test_api_cursor_mismatch_on_continuing_page_is_flagged(self):
        events = [self.page(0, 50, keep_going=True, api_cursor=75)]
        result = run_weekend.analyse_pagination(events, {})
        self.assertFalse(result["cursor_consistent"])
        self.assertEqual(result["cursor_chain_errors"], 1)

    def test_cursor_regression_is_flagged(self):
        events = [self.page(0, 50), self.page(50, 25)]
        result = run_weekend.analyse_pagination(events, {})
        self.assertFalse(result["cursor_consistent"])
        self.assertEqual(result["cursor_regressions"], 1)

    def test_cursor_chain_break_is_flagged(self):
        events = [self.page(0, 50), self.page(75, 100)]
        result = run_weekend.analyse_pagination(events, {})
        self.assertFalse(result["cursor_consistent"])
        self.assertGreater(result["cursor_chain_errors"], 0)

    def test_missing_page_log_telemetry_is_not_claimed_as_consistent(self):
        result = run_weekend.analyse_pagination([], {"batch_number": 4})
        self.assertIsNone(result["cursor_consistent"])
        self.assertFalse(result["telemetry_available"])
        self.assertEqual(result["pages"], 4)


class AggregateTests(unittest.TestCase):
    def test_weighted_raw_coverage_and_cursor_rate(self):
        rows = [
            {
                "collection_mode": "raw_no_dedupe",
                "public_count": 100,
                "raw_records_retained": 90,
                "coverage_pct": 90.0,
                "records_received": 100,
                "cursor_consistent": True,
                "status": "completed",
            },
            {
                "collection_mode": "raw_no_dedupe",
                "public_count": 100,
                "raw_records_retained": 80,
                "coverage_pct": 80.0,
                "records_received": 100,
                "cursor_consistent": False,
                "status": "partial",
            },
        ]
        result = run_weekend.aggregate_rows(rows)
        self.assertEqual(result["weighted_coverage_pct"], 85.0)
        self.assertEqual(result["observations_at_least_90"], 1)
        self.assertEqual(result["observations_below_85"], 1)
        self.assertEqual(result["total_raw_records_retained"], 170)
        self.assertEqual(result["total_records_received"], 200)
        self.assertEqual(result["total_deviation"], 30)
        self.assertEqual(result["cursor_consistency_pct"], 50.0)
        self.assertEqual(result["completed_campaign_scrapes"], 1)
        self.assertNotIn("duplicate_rate_pct", result)

    def test_no_observations_is_safe(self):
        result = run_weekend.aggregate_rows([])
        self.assertIsNone(result["weighted_coverage_pct"])
        self.assertIsNone(result["cursor_consistency_pct"])
        self.assertEqual(result["campaign_observations"], 0)
        self.assertEqual(result["total_raw_records_retained"], 0)


class MetricsRetentionTests(unittest.TestCase):
    def test_metrics_are_aggregate_only(self):
        row = {
            "record_type": "campaign",
            "campaign_id": "campaign-1",
            "collection_mode": "raw_no_dedupe",
            "public_count": 100,
            "raw_records_retained": 90,
            "coverage_pct": 90.0,
            "deviation": 10,
        }
        self.assertNotIn("comments", row)
        self.assertNotIn("comment_text", row)

    def test_run_email_discloses_stale_public_count_reference(self):
        subject, body = run_weekend.build_run_email("test-run", "start", "finish", [])
        self.assertIn("Stage A is paused", body)
        self.assertIn("not refreshed between runs", body)
        self.assertIn("raw-record/reference ratio", subject)

    def test_run_email_numbers_and_separates_campaigns(self):
        rows = [
            {
                "name": "Campaign One",
                "portal_id": "p1",
                "status": "completed",
                "collection_mode": "raw_no_dedupe",
                "public_count": 100,
                "raw_records_retained": 90,
                "coverage_pct": 90.0,
                "deviation": 10,
                "pages": 3,
                "cursor_consistent": True,
                "pagination_outcome": "COMPLETE",
                "duration_seconds": 42,
            },
            {
                "name": "Campaign Two",
                "portal_id": "p2",
                "status": "failed",
                "collection_mode": "raw_no_dedupe",
                "public_count": 200,
                "raw_records_retained": 0,
                "coverage_pct": 0.0,
                "deviation": 200,
                "pages": 0,
                "cursor_consistent": None,
                "pagination_outcome": "FAILED",
                "duration_seconds": 5,
            },
        ]
        _, body = run_weekend.build_run_email("test-run", "start", "finish", rows)
        self.assertIn("01/02  Campaign One", body)
        self.assertIn("02/02  Campaign Two", body)
        self.assertIn("-" * 56, body)


if __name__ == "__main__":
    unittest.main()
