"""SQLite Ignore List storage tests; no TikTok/network access."""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ignore_list_store import IgnoreListStore


VIDEO_ID = "7721630935023635732"
KEYWORDS = ("William", "bye", "😂", "i love")


def make_store(tmp_path, *, video_id=VIDEO_ID, keywords=KEYWORDS, legacy=None):
    return IgnoreListStore(
        db_path=tmp_path / "ignore_list.sqlite3",
        video_id=video_id,
        keywords=keywords,
        legacy_json_path=legacy,
    )


def test_imports_legacy_json_once_and_keeps_backup_unchanged(tmp_path):
    legacy = tmp_path / "legacy.json"
    original = {
        "schema_version": 1,
        "video_id": VIDEO_ID,
        "keywords": list(KEYWORDS),
        "comment_ids": ["old-1", "old-2", "old-2"],
    }
    legacy.write_text(json.dumps(original), encoding="utf-8")
    original_bytes = legacy.read_bytes()

    store = make_store(tmp_path, legacy=legacy)

    assert store.load_ids() == {"old-1", "old-2"}
    assert store.load_ids() == {"old-1", "old-2"}
    assert legacy.read_bytes() == original_bytes
    assert store.count_ids() == 2


def test_rejects_invalid_or_wrong_scope_legacy_json(tmp_path):
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps({
        "video_id": VIDEO_ID,
        "keywords": ["different"],
        "comment_ids": ["old-1"],
    }), encoding="utf-8")

    store = make_store(tmp_path, legacy=legacy)
    try:
        store.load_ids()
    except ValueError as error:
        assert "invalid or belongs to another" in str(error)
    else:
        raise AssertionError("Wrong-scope legacy data must not be imported")


def test_merge_is_atomic_idempotent_and_stores_ids_only(tmp_path):
    store = make_store(tmp_path)

    assert store.load_ids() == set()
    assert store.merge_ids({"id-1", "id-2", "id-2"}) == 2
    assert store.merge_ids({"id-2", "id-3"}) == 1
    assert store.load_ids() == {"id-1", "id-2", "id-3"}
    assert store.count_ids() == 3

    import sqlite3
    connection = sqlite3.connect(str(tmp_path / "ignore_list.sqlite3"))
    try:
        columns = {
            row[1] for row in connection.execute(
                "PRAGMA table_info(ignore_list_comment_ids)"
            )
        }
        assert columns == {
            "video_id", "keyword_json", "comment_id", "first_seen_at_utc"
        }
    finally:
        connection.close()


def test_video_and_keyword_scopes_are_isolated(tmp_path):
    base = make_store(tmp_path)
    other_video = make_store(tmp_path, video_id="9999999999999999999")
    other_keywords = make_store(
        tmp_path, keywords=("William", "different phrase")
    )

    base.merge_ids({"same-id"})
    other_video.merge_ids({"other-video-id"})
    other_keywords.merge_ids({"other-keyword-id"})

    assert base.load_ids() == {"same-id"}
    assert other_video.load_ids() == {"other-video-id"}
    assert other_keywords.load_ids() == {"other-keyword-id"}


def test_invalid_ids_are_rejected_before_any_insert(tmp_path):
    store = make_store(tmp_path)
    store.load_ids()

    try:
        store.merge_ids({"valid-id", ""})
    except ValueError:
        pass
    else:
        raise AssertionError("Empty IDs must be rejected")

    assert store.load_ids() == set()
