"""Diagnostics for deciding whether Ignore List IDs can bound pagination.

These checks inspect a fully collected run. They never stop collection and do
not imply TikTok guarantees stable ordering across requests or future runs.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Iterable

from keyword_matching import matching_keywords


def _evaluate_sequence(
    records: Iterable[dict[str, Any]],
    keywords: list[str],
    ignored_ids: set[str],
) -> dict[str, Any]:
    matching_records = 0
    known_matching_records = 0
    new_matching_after_first_known = 0
    missing_ids_after_first_known = 0
    first_known_seen = False

    for record in records:
        text = record.get("text")
        if not isinstance(text, str) or not matching_keywords(text, keywords):
            continue

        matching_records += 1
        raw_id = record.get("comment_id")
        comment_id = str(raw_id).strip() if raw_id is not None else ""
        is_known = bool(comment_id) and comment_id in ignored_ids

        if is_known:
            known_matching_records += 1
            first_known_seen = True
        elif first_known_seen:
            if comment_id:
                new_matching_after_first_known += 1
            else:
                missing_ids_after_first_known += 1

    if known_matching_records == 0:
        status = "insufficient_evidence_no_known_matching_id"
    elif new_matching_after_first_known or missing_ids_after_first_known:
        status = "unsafe_new_matching_record_after_known_id"
    else:
        status = "candidate_safe_for_observed_run_only"

    return {
        "status": status,
        "matching_records": matching_records,
        "known_matching_records": known_matching_records,
        "new_matching_after_first_known": new_matching_after_first_known,
        "missing_ids_after_first_known": missing_ids_after_first_known,
    }


def evaluate_incremental_pagination_order(
    comments: list[dict[str, Any]],
    top_level_count: int,
    keywords: list[str],
    ignored_ids: set[str],
) -> dict[str, Any]:
    """Evaluate observed old/new ID ordering without enabling early stopping."""
    if isinstance(top_level_count, bool) or not isinstance(top_level_count, int):
        raise ValueError("top_level_count must be an integer")
    if top_level_count < 0 or top_level_count > len(comments):
        raise ValueError("top_level_count is outside the collected comment range")
    if not keywords:
        raise ValueError("keywords must not be empty")

    top_level = comments[:top_level_count]
    replies = comments[top_level_count:]
    reply_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    unscoped_reply_records = 0

    for record in replies:
        parent_id = str(record.get("parent_comment_id") or "").strip()
        if parent_id:
            reply_groups[parent_id].append(record)
        else:
            unscoped_reply_records += 1

    top_result = _evaluate_sequence(top_level, keywords, ignored_ids)
    parent_results = [
        _evaluate_sequence(records, keywords, ignored_ids)
        for _parent_id, records in sorted(reply_groups.items())
    ]
    unsafe_reply_parents = sum(
        result["status"] == "unsafe_new_matching_record_after_known_id"
        for result in parent_results
    )
    reply_parents_without_boundary = sum(
        result["status"] == "insufficient_evidence_no_known_matching_id"
        for result in parent_results
    )

    if top_result["status"] == "unsafe_new_matching_record_after_known_id" or unsafe_reply_parents:
        overall = "unsafe"
    elif (
        top_result["status"] != "candidate_safe_for_observed_run_only"
        or reply_parents_without_boundary
        or unscoped_reply_records
    ):
        overall = "insufficient_evidence"
    else:
        overall = "candidate_safe_for_observed_run_only"

    return {
        "early_stop_enabled": False,
        "overall_observed_order": overall,
        "top_level": top_result,
        "reply_parent_groups": len(reply_groups),
        "reply_parents_with_new_matches_after_known": unsafe_reply_parents,
        "reply_parents_without_known_boundary": reply_parents_without_boundary,
        "unscoped_reply_records": unscoped_reply_records,
        "reply_matching_records": sum(item["matching_records"] for item in parent_results),
        "reply_known_matching_records": sum(
            item["known_matching_records"] for item in parent_results
        ),
        "reply_new_matching_after_first_known": sum(
            item["new_matching_after_first_known"] for item in parent_results
        ),
        "reply_missing_ids_after_first_known": sum(
            item["missing_ids_after_first_known"] for item in parent_results
        ),
        "decision": (
            "DO_NOT_ENABLE_EARLY_STOPPING"
            if overall != "candidate_safe_for_observed_run_only"
            else "OBSERVED_RUN_CANDIDATE_ONLY_MORE_LIVE_RUNS_REQUIRED"
        ),
    }
