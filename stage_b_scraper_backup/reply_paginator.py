"""Strict, bounded pagination for TikTok reply pages."""

from __future__ import annotations

from typing import Callable


MAX_REPLY_PAGES_PER_PARENT = 500


def _reported_total(value):
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("invalid reported total")
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    raise ValueError("invalid reported total")


def _has_more(value):
    if value is True:
        return True
    if value is False:
        return False
    if isinstance(value, int) and not isinstance(value, bool) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in {"0", "1", "true", "false"}:
        return value.strip().lower() in {"1", "true"}
    raise ValueError("invalid has_more value")


def _next_cursor(value, current):
    if isinstance(value, bool):
        raise ValueError("reply cursor is invalid")
    if isinstance(value, int):
        result = value
    elif isinstance(value, str) and value.isdigit():
        result = int(value)
    else:
        raise ValueError("reply cursor is missing or invalid")
    if result <= current or result > (2 ** 63 - 1):
        raise ValueError("reply cursor did not advance")
    return result


def collect_reply_pages(
    *,
    adapter,
    token_provider: Callable[[], str],
    parent_comment_id: str,
    deadline_check: Callable[[], bool] | None = None,
    on_malformed: Callable[[object, str], None] | None = None,
    max_pages: int = MAX_REPLY_PAGES_PER_PARENT,
) -> dict:
    """Fetch one parent's replies; never trust has_more=False over page evidence."""
    cursor = 0
    seen_cursors = {0}
    pages_requested = 0
    records_received = 0
    malformed_records = 0
    missing_comment_ids = 0
    reported_total_high_water = None
    records = []

    def quarantine(record, reason):
        nonlocal malformed_records
        malformed_records += 1
        if on_malformed is not None:
            on_malformed(record, reason)

    try:
        for _page_number in range(1, max_pages + 1):
            if deadline_check is not None and not deadline_check():
                return {
                    "outcome": "DEFERRED",
                    "error": "run_total_time_limit_reached",
                    "records": [],
                    "pages_requested": pages_requested,
                    "records_received": records_received,
                    "reported_total": reported_total_high_water,
                    "final_cursor": cursor,
                    "malformed_records": malformed_records,
                    "missing_comment_ids": missing_comment_ids,
                }

            batch = adapter.fetch_reply_page(
                parent_comment_id=parent_comment_id,
                cursor=cursor,
                token=token_provider(),
            )
            pages_requested += 1
            if not isinstance(batch, dict):
                quarantine(batch, "reply_response_not_object")
                raise ValueError("reply API response was not an object")
            if batch.get("error"):
                raise ValueError("reply API returned an error: " + str(batch["error"]))

            page_records = batch.get("comments")
            if not isinstance(page_records, list):
                quarantine(batch, "reply_comments_field_not_list")
                raise ValueError("reply comments field was not a list")
            records_received += len(page_records)

            page_total = _reported_total(batch.get("reported_total"))
            if page_total is not None:
                reported_total_high_water = (
                    page_total if reported_total_high_water is None
                    else max(reported_total_high_water, page_total)
                )

            for source_record in page_records:
                if not isinstance(source_record, dict):
                    quarantine(source_record, "reply_comment_not_object")
                    continue
                if not adapter.is_comment_record(source_record):
                    quarantine(source_record, "reply_comment_schema_unrecognized")
                    continue
                if not adapter.has_minimum_content(source_record):
                    quarantine(source_record, "reply_comment_text_missing_or_invalid")
                    continue
                if not adapter.has_comment_id(source_record):
                    missing_comment_ids += 1
                records.append(source_record)

            more = _has_more(batch.get("has_more"))
            should_continue = (
                more
                or bool(page_records)
                or (
                    reported_total_high_water is not None
                    and reported_total_high_water > cursor
                )
            )
            if not should_continue:
                return {
                    "outcome": "COMPLETE",
                    "error": None,
                    "records": records,
                    "pages_requested": pages_requested,
                    "records_received": records_received,
                    "reported_total": reported_total_high_water,
                    "final_cursor": cursor,
                    "malformed_records": malformed_records,
                    "missing_comment_ids": missing_comment_ids,
                }

            next_cursor = _next_cursor(batch.get("next_cursor"), cursor)
            if next_cursor in seen_cursors:
                raise ValueError("reply pagination repeated a cursor")
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        raise ValueError(f"reply pagination exceeded {max_pages} pages")
    except Exception as error:
        return {
            "outcome": "FAILED",
            "error": f"{type(error).__name__}: {error}",
            "records": [],
            "pages_requested": pages_requested,
            "records_received": records_received,
            "reported_total": reported_total_high_water,
            "final_cursor": cursor,
            "malformed_records": malformed_records,
            "missing_comment_ids": missing_comment_ids,
        }
