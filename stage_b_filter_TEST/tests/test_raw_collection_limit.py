import unittest

from stage_b_scraper.run_stage_b_from_sqlite import (
    raw_collection_comment_limit,
    scrape_with_raw_collection,
)


class RawCollectionLimitTests(unittest.TestCase):
    def test_minimum_limit_matches_weekend_collector(self):
        self.assertEqual(raw_collection_comment_limit(0), 10_000)
        self.assertEqual(raw_collection_comment_limit(5_000), 10_000)

    def test_adds_fifteen_percent_headroom(self):
        self.assertEqual(raw_collection_comment_limit(10_000), 11_500)
        self.assertEqual(raw_collection_comment_limit(20_000), 23_000)

    def test_hard_cap_matches_weekend_collector(self):
        self.assertEqual(raw_collection_comment_limit(30_000), 25_000)
        self.assertEqual(raw_collection_comment_limit(100_000), 25_000)

    def test_negative_public_count_is_rejected(self):
        with self.assertRaises(ValueError):
            raw_collection_comment_limit(-1)

    def test_production_invocation_enables_raw_mode_and_single_worker(self):
        class FakeEngine:
            MAX_COMMENTS = 1

            def __init__(self):
                self.call = None

            def scrape_videos_and_export(self, jobs, **kwargs):
                self.call = (jobs, kwargs)
                return {"results": []}

        engine = FakeEngine()
        result, limit = scrape_with_raw_collection(
            engine, "123456789", "creator", "test-run", 20_000
        )

        self.assertEqual(limit, 23_000)
        self.assertEqual(engine.MAX_COMMENTS, 23_000)
        self.assertEqual(engine.call[0], [("123456789", "creator")])
        self.assertEqual(engine.call[1]["max_workers"], 1)
        self.assertEqual(engine.call[1]["run_id"], "test-run")
        self.assertIs(engine.call[1]["raw_collection"], True)
        self.assertIs(engine.call[1]["export_outputs"], False)
        self.assertEqual(result, {"results": []})


if __name__ == "__main__":
    unittest.main()
