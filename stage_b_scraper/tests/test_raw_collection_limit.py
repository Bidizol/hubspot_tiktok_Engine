import unittest

from stage_b_scraper.run_stage_b_from_sqlite import raw_collection_comment_limit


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


if __name__ == "__main__":
    unittest.main()
