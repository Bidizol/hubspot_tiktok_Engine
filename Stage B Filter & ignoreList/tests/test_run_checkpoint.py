"""Checkpoint persistence and scope validation tests."""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from run_checkpoint import RunCheckpoint


VIDEO_ID = "7721630935023635732"
KEYWORDS = ("William", "bye", "😂", "i love")


def test_checkpoint_round_trip_is_atomic_and_owner_only(tmp_path):
    path = tmp_path / "run_checkpoint.json"
    store = RunCheckpoint(path=path, video_id=VIDEO_ID, keywords=KEYWORDS)
    payload = {
        "status": "top_level",
        "top_level_matches": [{"comment_id": "c1", "text": "William"}],
        "reply_parent_jobs": [{"event_sequence": 1, "parent_comment_id": "p1"}],
        "completed_reply_results": [],
        "paginator_state": {"cursor": 50, "cursor_history": [0, 50]},
    }

    store.save(payload)

    assert store.load() == {
        **payload,
        "schema_version": 1,
        "video_id": VIDEO_ID,
        "keywords": list(KEYWORDS),
    }
    assert path.stat().st_mode & 0o777 == 0o600
    assert not list(tmp_path.glob("*.tmp"))


def test_checkpoint_rejects_wrong_video_or_keyword_scope(tmp_path):
    path = tmp_path / "run_checkpoint.json"
    store = RunCheckpoint(path=path, video_id=VIDEO_ID, keywords=KEYWORDS)
    store.save({
        "status": "top_level",
        "top_level_matches": [],
        "reply_parent_jobs": [],
        "completed_reply_results": [],
    })

    wrong_video = RunCheckpoint(
        path=path, video_id="9999999999999999999", keywords=KEYWORDS
    )
    try:
        wrong_video.load()
    except ValueError as error:
        assert "another video/keyword scope" in str(error)
    else:
        raise AssertionError("Wrong video checkpoint must be rejected")


def test_checkpoint_rejects_corrupt_json_without_resetting_it(tmp_path):
    path = tmp_path / "run_checkpoint.json"
    path.write_text("{not-json", encoding="utf-8")
    before = path.read_bytes()
    store = RunCheckpoint(path=path, video_id=VIDEO_ID, keywords=KEYWORDS)

    try:
        store.load()
    except ValueError as error:
        assert "unreadable" in str(error)
    else:
        raise AssertionError("Corrupt checkpoint must not be treated as a new run")

    assert path.read_bytes() == before


def test_clear_removes_only_checkpoint(tmp_path):
    path = tmp_path / "run_checkpoint.json"
    backup = tmp_path / "ignore_list.sqlite3"
    backup.write_text("keep", encoding="utf-8")
    store = RunCheckpoint(path=path, video_id=VIDEO_ID, keywords=KEYWORDS)
    store.save({
        "status": "replies",
        "top_level_matches": [],
        "reply_parent_jobs": [],
        "completed_reply_results": [],
    })

    store.clear()

    assert not path.exists()
    assert backup.read_text(encoding="utf-8") == "keep"



def test_finalizing_checkpoint_can_be_loaded_for_commit_recovery(tmp_path):
    path = tmp_path / "run_checkpoint.json"
    output = tmp_path / "completed.json"
    output.write_text("{}", encoding="utf-8")
    store = RunCheckpoint(path=path, video_id=VIDEO_ID, keywords=KEYWORDS)
    store.save({
        "status": "finalizing",
        "top_level_matches": [],
        "reply_parent_jobs": [],
        "completed_reply_results": [],
        "final_new_ids": ["new-id"],
        "final_output_path": str(output),
    })

    loaded = store.load()

    assert loaded["status"] == "finalizing"
    assert loaded["final_new_ids"] == ["new-id"]
