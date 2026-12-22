"""Production top-level pagination high-water and resume regressions."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "stage_b_scraper"))

from comment_paginator import CommentPaginator, PaginatorOutcome
from http_transport import HTTPTransport
from platform_adapters.tiktok import TikTokAdapter


def test_reported_total_regression_does_not_cause_premature_completion(monkeypatch):
    adapter = TikTokAdapter(
        transport=HTTPTransport(),
        video_id="123456789",
        run_id="production-top-level-high-water-test",
    )
    batches = [
        {"comments": [{"cid": "c1", "text": "first"}], "has_more": False,
         "next_cursor": 50, "reported_total": 120, "page_size": 50},
        {"comments": [{"cid": "c2", "text": "second"}], "has_more": False,
         "next_cursor": 100, "reported_total": 120, "page_size": 50},
        {"comments": [], "has_more": False,
         "next_cursor": 100, "reported_total": 100, "page_size": 50},
        {"comments": [], "has_more": False,
         "next_cursor": 150, "reported_total": 100, "page_size": 50},
        {"comments": [], "has_more": False,
         "next_cursor": 150, "reported_total": 100, "page_size": 50},
    ]
    requested_cursors = []

    def fake_fetch_page(*, cursor, token):
        requested_cursors.append(cursor)
        if not batches:
            raise AssertionError("Unexpected extra top-level page request")
        return batches.pop(0)

    monkeypatch.setattr(adapter, "fetch_page", fake_fetch_page)
    paginator = CommentPaginator(
        video_id="123456789",
        run_id="production-top-level-high-water-test",
        adapter=adapter,
        transport=HTTPTransport(),
        max_batches=20,
        max_comments=100,
        terminal_confirmation_attempts=1,
        terminal_confirmation_interval_seconds=0,
        raw_collection=True,
    )
    retained = []
    result = paginator.run(
        initial_cursor=0,
        mstoken=lambda: "local-test-token",
        on_comment=lambda record: retained.append(record),
    )

    assert result.outcome == PaginatorOutcome.COMPLETE
    assert result.metadata.stop_reason == "terminal_page_stable_after_repeated_confirmation"
    assert requested_cursors == [0, 50, 100, 150, 150]
    assert [record["cid"] for record in retained] == ["c1", "c2"]
    assert result.metadata.records_received == 2


def test_paginator_restores_cursor_counters_and_reported_total_high_water(monkeypatch):
    adapter = TikTokAdapter(
        transport=HTTPTransport(),
        video_id="123456789",
        run_id="production-paginator-resume-test",
    )
    batches = [
        {"comments": [{"cid": "c2", "text": "second"}], "has_more": False,
         "next_cursor": 100, "reported_total": 100, "page_size": 50},
        {"comments": [], "has_more": False,
         "next_cursor": 100, "reported_total": 100, "page_size": 50},
        {"comments": [], "has_more": False,
         "next_cursor": 100, "reported_total": 100, "page_size": 50},
    ]
    requested_cursors = []

    def fake_fetch_page(*, cursor, token):
        requested_cursors.append(cursor)
        if not batches:
            raise AssertionError("Unexpected extra page request")
        return batches.pop(0)

    monkeypatch.setattr(adapter, "fetch_page", fake_fetch_page)
    paginator = CommentPaginator(
        video_id="123456789",
        run_id="production-paginator-resume-test",
        adapter=adapter,
        transport=HTTPTransport(),
        max_batches=20,
        max_comments=100,
        terminal_confirmation_attempts=1,
        terminal_confirmation_interval_seconds=0,
        raw_collection=True,
    )
    saved = []
    resume_state = {
        "video_id": "123456789",
        "cursor": 50,
        "cursor_history": [0, 50],
        "batch_number": 1,
        "records_received": 1,
        "records_returned": 1,
        "valid_comments_extracted": 1,
        "duplicate_comments": 0,
        "missing_comment_ids": 0,
        "malformed_rejected": 0,
        "consecutive_empty_batches": 0,
        "pages_without_new_comments": 0,
        "reported_total_high_water": 100,
    }

    result = paginator.run(
        initial_cursor=50,
        mstoken=lambda: "local-test-token",
        on_comment=lambda record: True,
        on_batch=lambda batch: saved.append(batch["resume_state"]),
        resume_state=resume_state,
    )

    assert result.outcome == PaginatorOutcome.COMPLETE
    assert requested_cursors == [50, 100, 100]
    assert result.metadata.batch_number == 2
    assert result.metadata.records_received == 2
    assert saved[0]["cursor"] == 100
    assert saved[0]["cursor_history"] == [0, 50, 100]
    assert saved[0]["reported_total_high_water"] == 100
