"""Compare two Williams KRM coverage-audit JSON outputs.

The union of IDs across the two runs is an observed comparison set, not a
claim about TikTok's complete comment inventory. No network/API calls occur.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path


def load_run(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    required = ("top_level_coverage", "reply_parent_coverage", "request_metrics")
    missing = [key for key in required if key not in data]
    if missing:
        raise ValueError(f"{path} is not a coverage-audit JSON; missing {missing}")
    return data


def id_set(values) -> set[str]:
    return {str(value) for value in values if value is not None and str(value)}


def pct(numerator: int, denominator: int) -> float | None:
    return round(100.0 * numerator / denominator, 2) if denominator else None


def summarize_run(path: Path, data: dict) -> dict:
    top = data["top_level_coverage"]
    reply_rows = data["reply_parent_coverage"]
    reply_ids = {
        (str(row["parent_comment_id"]), str(reply_id))
        for row in reply_rows
        for reply_id in row.get("unique_reply_ids", [])
        if row.get("parent_comment_id") is not None and reply_id is not None
    }
    return {
        "file": str(path),
        "started_at_utc": data.get("started_at_utc"),
        "finished_at_utc": data.get("finished_at_utc"),
        "elapsed_seconds": data.get("elapsed_seconds"),
        "pagination_outcome": data.get("pagination_outcome"),
        "pagination_stop_reason": data.get("pagination_stop_reason"),
        "top_level_records_observed": top.get("records_observed", 0),
        "top_level_records_without_ids": top.get("records_without_ids", 0),
        "top_level_unique_ids": len(id_set(top.get("comment_ids", []))),
        "top_level_duplicate_id_occurrences": top.get("duplicate_id_occurrences", 0),
        "reply_parents_collected": len(reply_rows),
        "reply_parents_with_errors": sum(bool(row.get("error")) for row in reply_rows),
        "reply_records_received": sum(row.get("records_received", 0) for row in reply_rows),
        "unique_parent_scoped_reply_ids": len(reply_ids),
        "reply_pages_requested": data["request_metrics"].get("reply_pages_requested", 0),
        "top_level_pages_requested": data["request_metrics"].get("top_level_pages_requested", 0),
        "logical_api_page_requests": data["request_metrics"].get("total_api_pages_requested", 0),
        "_top_ids": id_set(top.get("comment_ids", [])),
        "_reply_ids": reply_ids,
        "_reply_rows": {str(row["parent_comment_id"]): row for row in reply_rows
                        if row.get("parent_comment_id") is not None},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_a", type=Path)
    parser.add_argument("run_b", type=Path)
    args = parser.parse_args()

    a_data, b_data = load_run(args.run_a), load_run(args.run_b)
    a, b = summarize_run(args.run_a, a_data), summarize_run(args.run_b, b_data)

    top_intersection = a["_top_ids"] & b["_top_ids"]
    top_union = a["_top_ids"] | b["_top_ids"]
    reply_intersection = a["_reply_ids"] & b["_reply_ids"]
    reply_union = a["_reply_ids"] | b["_reply_ids"]

    parent_ids = set(a["_reply_rows"]) | set(b["_reply_rows"])
    parent_comparison = []
    for parent_id in sorted(parent_ids):
        row_a = a["_reply_rows"].get(parent_id, {})
        row_b = b["_reply_rows"].get(parent_id, {})
        ids_a = id_set(row_a.get("unique_reply_ids", []))
        ids_b = id_set(row_b.get("unique_reply_ids", []))
        ids_union = ids_a | ids_b
        ids_intersection = ids_a & ids_b
        expected_values = [
            row.get("expected_reply_count")
            for row in (row_a, row_b)
            if isinstance(row.get("expected_reply_count"), int)
            and not isinstance(row.get("expected_reply_count"), bool)
        ]
        parent_comparison.append({
            "parent_comment_id": parent_id,
            "run_a_unique_replies": len(ids_a),
            "run_b_unique_replies": len(ids_b),
            "shared_unique_replies": len(ids_intersection),
            "observed_union_replies": len(ids_union),
            "run_a_share_of_observed_union_pct": pct(len(ids_a), len(ids_union)),
            "run_b_share_of_observed_union_pct": pct(len(ids_b), len(ids_union)),
            "api_reported_reply_count_a": row_a.get("expected_reply_count"),
            "api_reported_reply_count_b": row_b.get("expected_reply_count"),
            "run_a_error": row_a.get("error"),
            "run_b_error": row_b.get("error"),
            "new_ids_in_b": sorted(ids_b - ids_a),
            "new_ids_in_a": sorted(ids_a - ids_b),
        })

    reported_count_rows = [
        row for row in parent_comparison
        if isinstance(row.get("api_reported_reply_count_a"), int)
        or isinstance(row.get("api_reported_reply_count_b"), int)
    ]
    parent_count_comparisons = []
    for row in parent_comparison:
        expected = row["api_reported_reply_count_b"]
        if expected is None:
            expected = row["api_reported_reply_count_a"]
        if isinstance(expected, int) and expected > 0:
            parent_count_comparisons.append({
                "parent_comment_id": row["parent_comment_id"],
                "api_reported_reply_count": expected,
                "observed_union_unique_replies": row["observed_union_replies"],
                "observed_union_vs_reported_pct": pct(row["observed_union_replies"], expected),
            })

    result = {
        "report": "williams_krm_two_run_coverage_comparison",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "interpretation": (
            "Observed-set comparison only. The union of two runs is not a verified "
            "denominator for all comments stored by TikTok. API-reported reply counts "
            "are diagnostic metadata, not an authoritative coverage denominator."
        ),
        "runs": [
            {key: value for key, value in a.items() if not key.startswith("_")},
            {key: value for key, value in b.items() if not key.startswith("_")},
        ],
        "top_level_comparison": {
            "run_a_unique_ids": len(a["_top_ids"]),
            "run_b_unique_ids": len(b["_top_ids"]),
            "shared_unique_ids": len(top_intersection),
            "observed_union_unique_ids": len(top_union),
            "run_a_share_of_observed_union_pct": pct(len(a["_top_ids"]), len(top_union)),
            "run_b_share_of_observed_union_pct": pct(len(b["_top_ids"]), len(top_union)),
            "jaccard_repeatability_pct": pct(len(top_intersection), len(top_union)),
            "new_ids_in_b": sorted(b["_top_ids"] - a["_top_ids"]),
            "new_ids_in_a": sorted(a["_top_ids"] - b["_top_ids"]),
        },
        "reply_comparison": {
            "run_a_unique_parent_scoped_reply_ids": len(a["_reply_ids"]),
            "run_b_unique_parent_scoped_reply_ids": len(b["_reply_ids"]),
            "shared_parent_scoped_reply_ids": len(reply_intersection),
            "observed_union_parent_scoped_reply_ids": len(reply_union),
            "run_a_share_of_observed_union_pct": pct(len(a["_reply_ids"]), len(reply_union)),
            "run_b_share_of_observed_union_pct": pct(len(b["_reply_ids"]), len(reply_union)),
            "jaccard_repeatability_pct": pct(len(reply_intersection), len(reply_union)),
            "parents_in_either_run": len(parent_ids),
            "parents_with_reported_reply_counts": len(reported_count_rows),
            "parent_reported_count_diagnostics": parent_count_comparisons,
            "per_parent": parent_comparison,
        },
    }

    report_dir = Path("comparison_logs")
    report_dir.mkdir(parents=True, exist_ok=True)
    report_path = report_dir / (
        "williams_krm_coverage_comparison_"
        + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + ".json"
    )
    report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\\n",
                           encoding="utf-8")
    print(json.dumps({
        "report_path": str(report_path),
        "top_level": result["top_level_comparison"],
        "replies": {
            key: value for key, value in result["reply_comparison"].items()
            if key != "per_parent" and key != "parent_reported_count_diagnostics"
        },
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
