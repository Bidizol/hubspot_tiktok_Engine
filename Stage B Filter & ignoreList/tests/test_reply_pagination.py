"""Regression tests for the standalone reply paginator.

All TikTok responses are local fixtures; these tests make no network requests.
"""
import importlib.util
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
RUNNER_PATH = ROOT / "run_mercedes_keyword_test.py"
SPEC = importlib.util.spec_from_file_location("isolated_keyword_runner", RUNNER_PATH)
runner = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(runner)


class FakeTokenManager:
    def get_token(self):
        return "test-token"


class FakeAdapter:
    def __init__(self, batches):
        self.batches = list(batches)
        self.cursors = []

    def fetch_reply_page(self, *, parent_comment_id, cursor, token):
        self.cursors.append(cursor)
        if not self.batches:
            raise AssertionError("Unexpected extra reply-page request")
        return self.batches.pop(0)

    def normalize_comment(self, video_id, record):
        return {
            "comment_id": str(record.get("cid", "")),
            "text": record.get("text", ""),
        }


@pytest.fixture(autouse=True)
def match_william(monkeypatch):
    monkeypatch.setattr(
        runner,
        "find_keyword_matches",
        lambda value: ["William"] if "William" in value else [],
    )


def collect(adapter, monkeypatch=None):
    return runner.collect_parent_replies(
        adapter=adapter,
        token_manager=FakeTokenManager(),
        parent_comment_id="parent-1",
        event_sequence=7,
        parent_page_number=2,
    )


def test_has_more_false_with_records_continues_until_empty_terminal_page():
    adapter = FakeAdapter([
        {
            "comments": [{"cid": "reply-1", "text": "William is here"}],
            "has_more": False,
            "next_cursor": 20,
            "reported_total": 21,
        },
        {
            "comments": [{"cid": "reply-2", "text": "William second reply"}],
            "has_more": False,
            "next_cursor": 40,
            "reported_total": 21,
        },
        {
            "comments": [],
            "has_more": False,
            "next_cursor": 40,
            "reported_total": 21,
        },
    ])

    result = collect(adapter)

    assert result["outcome"] == "COMPLETE"
    assert result["error"] is None
    assert result["pages_requested"] == 3
    assert result["records_received"] == 2
    assert result["reported_total"] == 21
    assert result["final_cursor"] == 40
    assert [match["comment_id"] for match in result["matches"]] == ["reply-1", "reply-2"]
    assert adapter.cursors == [0, 20, 40]


def test_has_more_false_empty_page_continues_when_reported_total_is_ahead():
    adapter = FakeAdapter([
        {
            "comments": [],
            "has_more": False,
            "next_cursor": 20,
            "reported_total": 35,
        },
        {
            "comments": [{"cid": "reply-2", "text": "William reply"}],
            "has_more": False,
            "next_cursor": 40,
            "reported_total": 35,
        },
        {
            "comments": [],
            "has_more": False,
            "next_cursor": 40,
            "reported_total": 35,
        },
    ])

    result = collect(adapter)

    assert result["outcome"] == "COMPLETE"
    assert result["pages_requested"] == 3
    assert result["records_received"] == 1
    assert result["final_cursor"] == 40
    assert adapter.cursors == [0, 20, 40]


def test_has_more_true_continues_even_when_page_is_empty():
    adapter = FakeAdapter([
        {
            "comments": [],
            "has_more": True,
            "next_cursor": 20,
            "reported_total": 25,
        },
        {
            "comments": [{"cid": "reply-3", "text": "William reply"}],
            "has_more": False,
            "next_cursor": 40,
            "reported_total": 25,
        },
        {
            "comments": [],
            "has_more": False,
            "next_cursor": 40,
            "reported_total": 25,
        },
    ])

    result = collect(adapter)

    assert result["outcome"] == "COMPLETE"
    assert result["pages_requested"] == 3
    assert result["records_received"] == 1


def test_nonempty_page_without_advancing_cursor_fails_instead_of_truncating():
    adapter = FakeAdapter([
        {
            "comments": [{"cid": "reply-4", "text": "William reply"}],
            "has_more": False,
            "next_cursor": 0,
            "reported_total": 1,
        },
    ])

    result = collect(adapter)

    assert result["outcome"] == "FAILED"
    assert result["error"] is not None
    assert "cursor did not advance" in result["error"]
    assert result["pages_requested"] == 1
    assert result["records_received"] == 1


def test_nonempty_page_with_missing_cursor_fails_instead_of_guessing():
    adapter = FakeAdapter([
        {
            "comments": [{"cid": "reply-5", "text": "William reply"}],
            "has_more": False,
            "reported_total": 1,
        },
    ])

    result = collect(adapter)

    assert result["outcome"] == "FAILED"
    assert result["error"] is not None
    assert result["pages_requested"] == 1


def test_invalid_reported_total_fails_closed():
    adapter = FakeAdapter([
        {
            "comments": [],
            "has_more": False,
            "next_cursor": 20,
            "reported_total": "unknown",
        },
    ])

    result = collect(adapter)

    assert result["outcome"] == "FAILED"
    assert "invalid reported total" in result["error"]


def test_repeated_cursor_fails_without_infinite_loop():
    adapter = FakeAdapter([
        {
            "comments": [],
            "has_more": True,
            "next_cursor": 20,
            "reported_total": 50,
        },
        {
            "comments": [],
            "has_more": True,
            "next_cursor": 20,
            "reported_total": 50,
        },
    ])

    result = collect(adapter)

    assert result["outcome"] == "FAILED"
    assert "repeated a cursor" in result["error"]
    assert adapter.cursors == [0, 20]


def test_empty_terminal_page_completes_when_no_more_evidence_exists():
    adapter = FakeAdapter([
        {
            "comments": [],
            "has_more": False,
            "next_cursor": 0,
            "reported_total": 0,
        },
    ])

    result = collect(adapter)

    assert result["outcome"] == "COMPLETE"
    assert result["error"] is None
    assert result["pages_requested"] == 1
    assert result["records_received"] == 0



def test_reply_worker_defers_before_next_page_when_run_deadline_is_reached():
    adapter = FakeAdapter([
        {
            "comments": [{"cid": "reply-late", "text": "William reply"}],
            "has_more": False,
            "next_cursor": 20,
            "reported_total": 21,
        }
    ])

    result = runner.collect_parent_replies(
        adapter=adapter,
        token_manager=FakeTokenManager(),
        parent_comment_id="parent-1",
        event_sequence=8,
        parent_page_number=3,
        deadline_monotonic=0,
    )

    assert result["outcome"] == "DEFERRED"
    assert result["error"] == "run_total_time_limit_reached"
    assert result["pages_requested"] == 0
    assert result["matches"] == []
    assert adapter.cursors == []


def test_reply_resource_limits_are_explicit_and_bounded():
    assert runner.REPLY_WORKERS == 2
    assert runner.MAX_REPLY_PARENT_JOBS == 10_000
    assert runner.MAX_REPLY_PAGES_PER_PARENT == 500
    assert runner.RUN_TOTAL_TIMEOUT_SECONDS == 3_600



def test_reply_parent_queue_guard_allows_limit_but_rejects_next_job():
    at_limit = [{} for _ in range(runner.MAX_REPLY_PARENT_JOBS - 1)]
    runner.ensure_reply_job_capacity(at_limit)
    at_limit.append({})

    with pytest.raises(
        runner.PaginationStop,
        match="max_reply_parent_jobs_reached",
    ):
        runner.ensure_reply_job_capacity(at_limit)
