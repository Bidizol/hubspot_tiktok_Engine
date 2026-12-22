"""Regression tests for top-level completion verification.

All API responses are local fixtures; no TikTok network requests are made.
"""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
RUNNER_PATH = ROOT / "run_mercedes_keyword_test.py"
SPEC = importlib.util.spec_from_file_location("isolated_keyword_runner_top_level", RUNNER_PATH)
runner = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(runner)


def test_reported_total_regression_does_not_cause_premature_completion(monkeypatch):
    adapter = runner.TikTokAdapter(
        transport=runner.HTTPTransport(),
        video_id="7721630935023635732",
        run_id="top-level-completion-regression-test",
    )
    batches = [
        # First two pages establish a high-water total of 120.
        {"comments": [{"cid": "c1", "text": "first"}], "has_more": False,
         "next_cursor": 50, "reported_total": 120, "page_size": 50},
        {"comments": [{"cid": "c2", "text": "second"}], "has_more": False,
         "next_cursor": 100, "reported_total": 120, "page_size": 50},
        # API total unexpectedly falls to 100 at cursor 100. The earlier
        # total of 120 must still force pagination beyond this cursor.
        {"comments": [], "has_more": False,
         "next_cursor": 100, "reported_total": 100, "page_size": 50},
        # The high-water total has now been passed; stable empty terminal
        # responses may confirm completion.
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

    paginator = runner.CommentPaginator(
        video_id="7721630935023635732",
        run_id="top-level-completion-regression-test",
        adapter=adapter,
        transport=runner.HTTPTransport(),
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

    assert result.outcome == runner.PaginatorOutcome.COMPLETE
    assert result.metadata.stop_reason == "terminal_page_stable_after_repeated_confirmation"
    assert requested_cursors == [0, 50, 100, 150, 150]
    assert [record["cid"] for record in retained] == ["c1", "c2"]
    assert result.metadata.records_received == 2
