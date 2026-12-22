"""Cross-component regression tests for completion and checkpoint recovery.

All API pages are local fixtures. No TikTok, HubSpot, or Supabase calls occur.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
SPEC = importlib.util.spec_from_file_location(
    "isolated_keyword_runner_pipeline_regressions",
    ROOT / "run_mercedes_keyword_test.py",
)
runner = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(runner)


def test_resource_limit_truncation_cannot_be_reported_as_complete():
    adapter = runner.TikTokAdapter(
        transport=runner.HTTPTransport(),
        video_id=runner.VIDEO_ID,
        run_id="resource-limit-regression",
    )

    def fake_fetch_page(*, cursor, token):
        return {
            "comments": [{"cid": "c1", "text": "unmatched"}],
            "has_more": True,
            "next_cursor": 50,
            "reported_total": 100,
            "page_size": 50,
        }

    adapter.fetch_page = fake_fetch_page
    paginator = runner.CommentPaginator(
        video_id=runner.VIDEO_ID,
        run_id="resource-limit-regression",
        adapter=adapter,
        transport=runner.HTTPTransport(),
        max_batches=10,
        max_comments=100,
        terminal_confirmation_attempts=1,
        terminal_confirmation_interval_seconds=0,
        raw_collection=True,
    )

    result = paginator.run(
        initial_cursor=0,
        mstoken=lambda: "fixture-token",
        on_comment=lambda record: (_ for _ in ()).throw(
            runner.PaginationStop("max_reply_parent_jobs_reached")
        ),
    )

    assert result.outcome == runner.PaginatorOutcome.TRUNCATED_LIMIT
    assert result.metadata.stop_reason == "max_reply_parent_jobs_reached"
    assert runner.collection_is_complete(result.outcome, [], 0, 0) is False


@pytest.mark.parametrize(
    ("pagination_outcome", "reply_errors", "malformed_rejected", "malformed_quarantined"),
    [
        (runner.PaginatorOutcome.TRUNCATED_LIMIT, [], 0, 0),
        (runner.PaginatorOutcome.COMPLETE, [{"error": "reply_pending"}], 0, 0),
        (runner.PaginatorOutcome.COMPLETE, [], 1, 0),
        (runner.PaginatorOutcome.COMPLETE, [], 0, 1),
    ],
)
def test_any_incomplete_component_blocks_ignore_list_eligibility(
    pagination_outcome, reply_errors, malformed_rejected, malformed_quarantined
):
    assert runner.collection_is_complete(
        pagination_outcome,
        reply_errors,
        malformed_rejected,
        malformed_quarantined,
    ) is False


def test_clean_top_level_and_reply_collection_is_eligible_for_finalization():
    assert runner.collection_is_complete(
        runner.PaginatorOutcome.COMPLETE,
        [],
        0,
        0,
    ) is True


class FakeFinalizingCheckpoint:
    def __init__(self, payload):
        self.payload = payload
        self.cleared = False

    def load(self):
        return self.payload

    def clear(self):
        self.cleared = True


def prepare_finalizing_recovery(monkeypatch, tmp_path, payload):
    output_path = tmp_path / "completed-output.json"
    output_path.write_text("{}", encoding="utf-8")
    checkpoint = FakeFinalizingCheckpoint({
        "status": "finalizing",
        "final_new_ids": ["comment-1", "comment-2"],
        "final_output_path": str(output_path),
        **(payload or {}),
    })
    merged = []

    monkeypatch.setattr(runner, "validate_fixed_target", lambda: None)
    monkeypatch.setattr(runner, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(runner, "QUARANTINE_DIR", tmp_path / "quarantine")
    monkeypatch.setattr(runner, "RunCheckpoint", lambda **kwargs: checkpoint)
    monkeypatch.setattr(runner, "save_ignore_ids", lambda ids: merged.append(set(ids)))
    return checkpoint, merged


def test_finalizing_checkpoint_recovers_ignore_list_without_rescraping(
    monkeypatch, tmp_path
):
    checkpoint, merged = prepare_finalizing_recovery(
        monkeypatch, tmp_path, payload={}
    )

    result = runner._main_locked("finalizing-recovery-test")

    assert result == 0
    assert merged == [{"comment-1", "comment-2"}]
    assert checkpoint.cleared is True


def test_invalid_finalizing_checkpoint_never_advances_ignore_list(
    monkeypatch, tmp_path
):
    checkpoint, merged = prepare_finalizing_recovery(
        monkeypatch,
        tmp_path,
        payload={"final_new_ids": ["comment-1", ""]},
    )

    with pytest.raises(ValueError, match="Finalizing checkpoint is incomplete"):
        runner._main_locked("invalid-finalizing-recovery-test")

    assert merged == []
    assert checkpoint.cleared is False
