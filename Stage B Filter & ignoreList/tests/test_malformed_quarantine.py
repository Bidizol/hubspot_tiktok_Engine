"""Malformed-record quarantine and completion-gating regression tests."""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
RUNNER_PATH = ROOT / "run_mercedes_keyword_test.py"
SPEC = importlib.util.spec_from_file_location("isolated_keyword_runner_malformed", RUNNER_PATH)
runner = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(runner)


def make_paginator(monkeypatch, first_page):
    adapter = runner.TikTokAdapter(
        transport=runner.HTTPTransport(),
        video_id="7721630935023635732",
        run_id="malformed-quarantine-test",
    )
    batches = [
        first_page,
        {"comments": [], "has_more": False, "next_cursor": 50, "reported_total": None, "page_size": 50},
        {"comments": [], "has_more": False, "next_cursor": 50, "reported_total": None, "page_size": 50},
    ]

    def fake_fetch_page(*, cursor, token):
        if not batches:
            raise AssertionError("Unexpected API request")
        return batches.pop(0)

    monkeypatch.setattr(adapter, "fetch_page", fake_fetch_page)
    return runner.CommentPaginator(
        video_id="7721630935023635732",
        run_id="malformed-quarantine-test",
        adapter=adapter,
        transport=runner.HTTPTransport(),
        max_batches=10,
        max_comments=100,
        terminal_confirmation_attempts=1,
        terminal_confirmation_interval_seconds=0,
    )


def test_malformed_record_is_quarantined_and_blocks_collection_completion(tmp_path, monkeypatch):
    paginator = make_paginator(monkeypatch, {
        "comments": [{"cid": "bad-1", "text": None}, {"cid": "good-1", "text": "unmatched"}],
        "has_more": False,
        "next_cursor": 50,
        "reported_total": None,
        "page_size": 50,
    })
    quarantine_path = tmp_path / "malformed.jsonl"
    quarantined = []

    def quarantine(record, reason):
        runner.append_quarantine_record(
            quarantine_path,
            video_id="7721630935023635732",
            source_type="top_level",
            record=record,
            reason=reason,
        )
        quarantined.append((record, reason))

    result = paginator.run(
        initial_cursor=0,
        mstoken=lambda: "local-test-token",
        on_comment=lambda record: True,
        on_malformed_comment=quarantine,
    )

    assert result.outcome == runner.PaginatorOutcome.COMPLETE
    assert result.metadata.malformed_rejected == 1
    assert len(quarantined) == 1
    stored = json.loads(quarantine_path.read_text(encoding="utf-8").strip())
    assert stored["reason"] == "comment_text_missing_or_invalid"
    assert stored["record"]["cid"] == "bad-1"
    assert not runner.collection_is_complete(
        result.outcome, [], result.metadata.malformed_rejected, len(quarantined)
    )


def test_quarantine_write_failure_prevents_completion(monkeypatch):
    paginator = make_paginator(monkeypatch, {
        "comments": [{"cid": "bad-2", "text": None}, {"cid": "good-2", "text": "unmatched"}],
        "has_more": False,
        "next_cursor": 50,
        "reported_total": None,
        "page_size": 50,
    })

    def fail_quarantine(record, reason):
        raise OSError("disk unavailable")

    result = paginator.run(
        initial_cursor=0,
        mstoken=lambda: "local-test-token",
        on_comment=lambda record: True,
        on_malformed_comment=fail_quarantine,
    )

    assert result.outcome == runner.PaginatorOutcome.FAILED_RESUMABLE
    assert result.metadata.stop_reason == "malformed_comment_quarantine_failed"


def test_missing_comment_id_is_counted_without_discarding_valid_comment(monkeypatch):
    paginator = make_paginator(monkeypatch, {
        "comments": [{"text": "William please"}],
        "has_more": False,
        "next_cursor": 50,
        "reported_total": None,
        "page_size": 50,
    })
    retained = []
    result = paginator.run(
        initial_cursor=0,
        mstoken=lambda: "local-test-token",
        on_comment=lambda record: retained.append(record),
    )

    assert result.outcome == runner.PaginatorOutcome.COMPLETE
    assert result.metadata.missing_comment_ids == 1
    assert len(retained) == 1
    assert runner.collection_is_complete(result.outcome, [], 0, 0)


def test_quarantine_writer_removes_sensitive_fields(tmp_path):
    path = tmp_path / "quarantine.jsonl"
    runner.append_quarantine_record(
        path,
        video_id="7721630935023635732",
        source_type="top_level",
        record={"cid": "bad-3", "text": None, "msToken": "do-not-store"},
        reason="comment_text_missing_or_invalid",
    )

    stored = json.loads(path.read_text(encoding="utf-8").strip())
    assert stored["record"]["cid"] == "bad-3"
    assert "msToken" not in stored["record"]

def test_malformed_reply_record_is_reported_and_blocks_completion(monkeypatch):
    adapter = runner.TikTokAdapter(
        transport=runner.HTTPTransport(),
        video_id="7721630935023635732",
        run_id="malformed-reply-test",
    )
    batches = [
        {"comments": [None, {"cid": "reply-1", "text": "William"}],
         "has_more": False, "next_cursor": 20, "reported_total": None, "error": None},
        {"comments": [], "has_more": False, "next_cursor": 20,
         "reported_total": None, "error": None},
    ]

    def fake_reply_page(*, parent_comment_id, cursor, token):
        return batches.pop(0)

    monkeypatch.setattr(adapter, "fetch_reply_page", fake_reply_page)

    class TokenManager:
        def get_token(self):
            return "local-test-token"

    result = runner.collect_parent_replies(
        adapter=adapter,
        token_manager=TokenManager(),
        parent_comment_id="parent-1",
        event_sequence=1,
        parent_page_number=1,
    )

    assert result["outcome"] == "COMPLETE"
    assert len(result["malformed_records"]) == 1
    assert result["malformed_records"][0]["reason"] == "comment_record_not_object"
    assert len(result["matches"]) == 1
    assert not runner.collection_is_complete(
        runner.PaginatorOutcome.COMPLETE,
        [],
        len(result["malformed_records"]),
        len(result["malformed_records"]),
    )


def test_reply_without_comment_id_is_counted_and_match_is_retained(monkeypatch):
    adapter = runner.TikTokAdapter(
        transport=runner.HTTPTransport(),
        video_id="7721630935023635732",
        run_id="reply-missing-id-test",
    )
    batches = [
        {"comments": [{"text": "William please"}],
         "has_more": False, "next_cursor": 20, "reported_total": None, "error": None},
        {"comments": [], "has_more": False, "next_cursor": 20,
         "reported_total": None, "error": None},
    ]

    def fake_reply_page(*, parent_comment_id, cursor, token):
        return batches.pop(0)

    monkeypatch.setattr(adapter, "fetch_reply_page", fake_reply_page)

    class TokenManager:
        def get_token(self):
            return "local-test-token"

    result = runner.collect_parent_replies(
        adapter=adapter,
        token_manager=TokenManager(),
        parent_comment_id="parent-2",
        event_sequence=2,
        parent_page_number=1,
    )

    assert result["outcome"] == "COMPLETE"
    assert result["missing_comment_ids"] == 1
    assert len(result["matches"]) == 1
    assert result["matches"][0]["comment_id"] is None
