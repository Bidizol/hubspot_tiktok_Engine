"""Reply count diagnostics tests; no network calls."""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
SPEC = importlib.util.spec_from_file_location(
    "isolated_keyword_runner_counts", ROOT / "run_mercedes_keyword_test.py"
)
runner = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(runner)


def test_equal_counts_report_no_mismatch():
    result = runner.reply_count_diagnostic(12, 12, 12)
    assert result["mismatch"] is False
    assert result["mismatch_reasons"] == []
    assert result["parent_count_minus_observed"] == 0
    assert result["endpoint_total_minus_observed"] == 0


def test_parent_and_endpoint_count_drift_is_reported_not_failed():
    result = runner.reply_count_diagnostic(15, 11, 13)
    assert result["mismatch"] is True
    assert set(result["mismatch_reasons"]) == {
        "parent_reply_count_vs_observed",
        "endpoint_reported_total_vs_observed",
        "parent_reply_count_vs_endpoint_total",
    }
    assert result["interpretation"] == (
        "diagnostic_only_counts_may_change_or_be_inconsistent"
    )


def test_missing_count_sources_remain_unknown():
    result = runner.reply_count_diagnostic(None, 4, None)
    assert result["mismatch"] is False
    assert result["parent_reported_reply_count"] is None
    assert result["endpoint_reported_total"] is None
    assert result["observed_reply_records"] == 4


def test_endpoint_total_can_be_compared_without_parent_count():
    result = runner.reply_count_diagnostic(None, 4, 6)
    assert result["mismatch"] is True
    assert result["mismatch_reasons"] == [
        "endpoint_reported_total_vs_observed"
    ]
    assert result["endpoint_total_minus_observed"] == 2
