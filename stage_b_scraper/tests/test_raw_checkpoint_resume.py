from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from stage_b_scraper.cache_safety import load_cache_safe, save_and_load_cache_safe


class RawCollectionCheckpointTests(unittest.TestCase):
    def test_resume_state_round_trips_with_checkpoint_integrity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = {
                "video_id": "123456789",
                "cursor": 50,
                "cursor_history": [0, 50],
                "batch_number": 1,
                "records_received": 50,
                "records_returned": 50,
                "valid_comments_extracted": 50,
                "duplicate_comments": 0,
                "missing_comment_ids": 0,
                "malformed_rejected": 0,
                "consecutive_empty_batches": 0,
                "pages_without_new_comments": 0,
                "reported_total_high_water": 100,
            }
            path, error = save_and_load_cache_safe(
                cache_dir=root,
                worker_id=1,
                video_id="123456789",
                comments=[{"comment_id": "c1", "text": "sample"}],
                seen_cids=set(),
                batch_number=1,
                cursor=50,
                is_final=False,
                completion_state="IN_PROGRESS",
                run_id="run-1",
                resume_state=state,
            )
            self.assertIsNone(error)
            self.assertTrue(path.is_file())
            cached, status = load_cache_safe(root, 1, "123456789")
            self.assertIsNotNone(cached)
            self.assertEqual(status, "valid")
            self.assertEqual(cached["resume_state"], state)

    def test_resume_state_with_wrong_cursor_is_rejected_before_write(self):
        with tempfile.TemporaryDirectory() as directory:
            state = {"video_id": "123456789", "cursor": 40}
            path, error = save_and_load_cache_safe(
                cache_dir=Path(directory),
                worker_id=1,
                video_id="123456789",
                comments=[],
                seen_cids=set(),
                batch_number=1,
                cursor=50,
                is_final=False,
                completion_state="IN_PROGRESS",
                run_id="run-1",
                resume_state=state,
            )
            self.assertIsNone(path)
            self.assertIn("resume_state", error)


if __name__ == "__main__":
    unittest.main()
