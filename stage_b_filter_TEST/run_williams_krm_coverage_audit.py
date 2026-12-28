"""Standalone Williams KRM coverage audit with concurrent reply collection.

Captures comment/reply IDs and per-parent reply metrics only for coverage analysis.
Does not write to the production pipeline, Supabase, or HubSpot.
"""

from __future__ import annotations

import json
import logging
import math
import re
import sys
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import config
from comment_paginator import CommentPaginator, PaginatorOutcome
from http_transport import HTTPTransport
from platform_adapters import TikTokAdapter
from token_manager import TokenManager


# Fixed test scope: do not accept a campaign list or alternate URL.
VIDEO_URL = "https://www.tiktok.com/@williamlast_krm/video/7721630935023635732"
VIDEO_ID = "7721630935023635732"
KEYWORDS = ("william", "i love", "😁")
AUTHOR = "williamlast_krm"

# Keep two active reply workers and cap all outstanding reply jobs.
# Backpressure pauses top-level processing; no parent job is discarded.
REPLY_WORKERS = 2
MAX_PENDING_REPLY_FUTURES = REPLY_WORKERS * 2
MAX_REPLY_PAGES_PER_PARENT = 500
MAX_REPLY_CURSOR_VALUE = (2 ** 63) - 1

OUTPUT_DIR = Path(__file__).resolve().parent / "test_output"


def validate_fixed_target() -> None:
    parsed = urlsplit(VIDEO_URL)
    match = re.fullmatch(r"/@williamlast_krm/video/(\d+)", parsed.path)
    if parsed.scheme != "https" or parsed.hostname != "www.tiktok.com":
        raise ValueError("The fixed target must remain the configured Williamlast KRM TikTok URL.")
    if not match or match.group(1) != VIDEO_ID:
        raise ValueError("The fixed URL and video ID do not match.")


def find_keyword_matches(comment_text: str) -> list[str]:
    """Return configured phrases found in a comment, ignoring case/whitespace."""
    normalized_text = " ".join(comment_text.split()).casefold()
    return [
        keyword for keyword in KEYWORDS
        if " ".join(keyword.split()).casefold() in normalized_text
    ]



def _source_comment_id(value: object) -> str | None:
    """Read TikTok's top-level cid without building a normalized record."""
    if isinstance(value, bool) or value is None or not isinstance(value, (str, int)):
        return None
    candidate = str(value).strip()
    return candidate or None


def _source_reply_count(record: dict) -> int | None:
    """Mirror the adapter's non-negative reply-count parsing for parent discovery."""
    value = record.get("reply_comment_total", record.get("reply_count"))
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value >= 0 and value.is_integer() else None
    if isinstance(value, str):
        try:
            parsed = int(value.strip())
            return parsed if parsed >= 0 else None
        except (ValueError, TypeError):
            return None
    return None

def parse_has_more(value: object) -> bool:
    """Parse explicit TikTok has_more values without treating missing data as terminal."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value in (0, 1):
            return bool(value)
        raise ValueError("Reply API returned invalid has_more metadata")
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true"}:
            return True
        if normalized in {"0", "false"}:
            return False
    raise ValueError("Reply API returned invalid has_more metadata")


def should_schedule_reply_parent(parent_id: str, parent_states: dict[str, str]) -> bool:
    """Allow one in-flight/successful reply crawl per ID; permit retry after failure."""
    if not isinstance(parent_id, str) or not parent_id.strip():
        return False
    normalized_id = parent_id.strip()
    if parent_states.get(normalized_id) in {"scheduled", "complete"}:
        return False
    parent_states[normalized_id] = "scheduled"
    return True


def parse_next_cursor(value: object, current_cursor: int) -> int:
    if isinstance(value, bool):
        raise ValueError("Reply API returned an invalid cursor")
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if (
        not isinstance(value, int)
        or value <= current_cursor
        or value > MAX_REPLY_CURSOR_VALUE
    ):
        raise ValueError("Reply API cursor did not advance within the supported range")
    return value


def collect_parent_replies(
    *,
    adapter: TikTokAdapter,
    token_manager: TokenManager,
    parent_comment_id: str,
    expected_reply_count: int,
    event_sequence: int,
    parent_page_number: int,
) -> dict:
    """Fetch every reply page for one parent, sequentially and independently."""
    cursor = 0
    seen_cursors = {cursor}
    pages_requested = 0
    records_received = 0
    matches: list[dict] = []
    # Diagnostic only: track reply IDs across pages for this parent.
    seen_reply_ids: dict[str, int] = {}

    try:
        for reply_page_number in range(1, MAX_REPLY_PAGES_PER_PARENT + 1):
            token = token_manager.get_token()
            pages_requested += 1
            batch = adapter.fetch_reply_page(
                parent_comment_id=parent_comment_id,
                cursor=cursor,
                token=token,
            )

            if not isinstance(batch, dict):
                raise ValueError("Reply API response was not an object")
            if batch.get("error"):
                raise ValueError("Reply API returned an error: " + str(batch["error"]))
            records = batch.get("comments")
            if not isinstance(records, list):
                raise ValueError("Reply API comments field was not a list")

            # Diagnostic only: capture the API page boundary without changing
            # pagination, extraction, filtering, or retained output.
            page_comment_ids = [
                _source_comment_id(record.get("cid"))
                if isinstance(record, dict) else None
                for record in records
            ]
            repeated_ids = []
            for comment_id in page_comment_ids:
                if comment_id is None:
                    continue
                previous_page = seen_reply_ids.get(comment_id)
                if previous_page is not None:
                    repeated_ids.append({
                        "comment_id": comment_id,
                        "previous_page_number": previous_page,
                    })
                else:
                    seen_reply_ids[comment_id] = reply_page_number

            logging.info(
                "REPLY_PAGE_DIAGNOSTIC %s",
                json.dumps({
                    "parent_comment_id": parent_comment_id,
                    "reply_page_number": reply_page_number,
                    "requested_cursor": cursor,
                    "returned_cursor": batch.get("next_cursor"),
                    "records_received": len(records),
                    "first_comment_id": (
                        page_comment_ids[0] if page_comment_ids else None
                    ),
                    "last_comment_id": (
                        page_comment_ids[-1] if page_comment_ids else None
                    ),
                    "repeated_ids": repeated_ids,
                }, sort_keys=True),
            )

            records_received += len(records)
            for record_index, source_record in enumerate(records):
                if not isinstance(source_record, dict):
                    continue

                raw_text = source_record.get("text")
                comment_text = (
                    raw_text if isinstance(raw_text, str)
                    else str(raw_text or "")
                )
                matched_keywords = find_keyword_matches(comment_text)
                if not matched_keywords:
                    continue

                normalized = adapter.normalize_comment(VIDEO_ID, source_record)
                # The endpoint establishes the parent relationship. Do not
                # depend on TikTok returning a consistent reply_id field.
                normalized["parent_comment_id"] = parent_comment_id
                normalized["is_reply"] = True

                matches.append({
                    "event_sequence": event_sequence,
                    "page_number": parent_page_number,
                    "source_type": "reply",
                    "reply_page_number": reply_page_number,
                    "record_index": record_index,
                    "matched_keywords": matched_keywords,
                    "comment_id": normalized.get("comment_id"),
                    "parent_comment_id": parent_comment_id,
                    "text": comment_text,
                    "normalized": normalized,
                        })

            has_more = parse_has_more(batch.get("has_more"))
            if not has_more:
                return {
                    "parent_comment_id": parent_comment_id,
                    "expected_reply_count": expected_reply_count,
                    "event_sequence": event_sequence,
                    "pages_requested": pages_requested,
                    "records_received": records_received,
                    "unique_reply_ids": list(seen_reply_ids),
                    "unique_reply_count": len(seen_reply_ids),
                    "matches": matches,
                    "error": None,
                }

            next_cursor = parse_next_cursor(batch.get("next_cursor"), cursor)
            if next_cursor in seen_cursors:
                raise ValueError("Reply pagination repeated a cursor")
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        raise ValueError(
            f"Reply pagination exceeded {MAX_REPLY_PAGES_PER_PARENT} pages"
        )

    except Exception as error:
        return {
            "parent_comment_id": parent_comment_id,
            "expected_reply_count": expected_reply_count,
            "event_sequence": event_sequence,
            "pages_requested": pages_requested,
            "records_received": records_received,
            "unique_reply_ids": list(seen_reply_ids),
            "unique_reply_count": len(seen_reply_ids),
            "matches": matches,
            "error": f"{type(error).__name__}: {error}",
        }



class DiagnosticTikTokAdapter(TikTokAdapter):
    """TEST2-only raw page diagnostics; does not alter pagination decisions."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._top_level_seen_ids: set[str] = set()
        self.all_top_level_ids: list[str] = []
        self.top_level_records_received = 0
        self.top_level_records_without_ids = 0
        self._timing_lock = threading.Lock()
        self._timing_metrics = {
            "top_level_adapter_fetch_calls": 0,
            "top_level_adapter_fetch_seconds": 0.0,
            "reply_adapter_fetch_calls": 0,
            "reply_adapter_fetch_seconds": 0.0,
        }

    def _record_fetch_timing(self, kind: str, elapsed: float) -> None:
        with self._timing_lock:
            self._timing_metrics[kind + "_calls"] += 1
            self._timing_metrics[kind + "_seconds"] += elapsed

    def timing_snapshot(self) -> dict:
        with self._timing_lock:
            return {
                key: round(value, 3) if key.endswith("_seconds") else value
                for key, value in self._timing_metrics.items()
            }

    def fetch_reply_page(self, *, parent_comment_id: str, cursor: int, token: str) -> dict:
        started = time.monotonic()
        try:
            return super().fetch_reply_page(
                parent_comment_id=parent_comment_id, cursor=cursor, token=token
            )
        finally:
            self._record_fetch_timing(
                "reply_adapter_fetch", time.monotonic() - started
            )

    def fetch_page(self, *, cursor: int, token: str) -> dict:
        started = time.monotonic()
        try:
            batch = super().fetch_page(cursor=cursor, token=token)
        finally:
            self._record_fetch_timing(
                "top_level_adapter_fetch", time.monotonic() - started
            )
        records = batch.get("comments") if isinstance(batch, dict) else None
        records = records if isinstance(records, list) else []
        ids = [
            _source_comment_id(record.get("cid"))
            if isinstance(record, dict) else None
            for record in records
        ]
        valid_ids = [item for item in ids if item is not None]
        self.top_level_records_received += len(records)
        self.top_level_records_without_ids += len(records) - len(valid_ids)
        self.all_top_level_ids.extend(valid_ids)
        repeated_ids = [item for item in valid_ids if item in self._top_level_seen_ids]
        within_page_seen = set()
        within_page_repeats = []
        for item in valid_ids:
            if item in within_page_seen:
                within_page_repeats.append(item)
            within_page_seen.add(item)
        self._top_level_seen_ids.update(valid_ids)

        times = [
            record.get("create_time")
            for record in records
            if isinstance(record, dict) and record.get("create_time") is not None
        ]
        logging.info(
            "TOP_LEVEL_RAW_PAGE_DIAGNOSTIC %s",
            json.dumps({
                "requested_cursor": cursor,
                "api_returned_cursor": batch.get("next_cursor") if isinstance(batch, dict) else None,
                "has_more": batch.get("has_more") if isinstance(batch, dict) else None,
                "reported_total": batch.get("reported_total") if isinstance(batch, dict) else None,
                "records_received": len(records),
                "records_with_ids": len(valid_ids),
                "unique_ids_in_page": len(within_page_seen),
                "ids_repeated_from_prior_pages": repeated_ids,
                "ids_repeated_within_page": within_page_repeats,
                "first_comment_id": valid_ids[0] if valid_ids else None,
                "last_comment_id": valid_ids[-1] if valid_ids else None,
                "first_create_time": times[0] if times else None,
                "last_create_time": times[-1] if times else None,
            }, sort_keys=True),
        )
        return batch

def main() -> int:
    validate_fixed_target()
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    transport = HTTPTransport(
        connect_timeout=config.HTTP_CONNECT_TIMEOUT_SECONDS,
        read_timeout=config.HTTP_READ_TIMEOUT_SECONDS,
        overall_timeout=config.HTTP_TOTAL_TIMEOUT_SECONDS,
        proxy_url=config.get_proxy_url() or None,
        proxy_required=config.PROXY_REQUIRED,
        max_response_bytes=config.HTTP_MAX_RESPONSE_BYTES,
        max_retries=config.HTTP_MAX_RETRIES,
    )
    token_manager = TokenManager(worker_id=1, transport=transport)
    adapter = DiagnosticTikTokAdapter(
        transport=transport,
        video_id=VIDEO_ID,
        run_id="williamlast-krm-keyword-test-" + uuid.uuid4().hex,
    )
    paginator = CommentPaginator(
        video_id=VIDEO_ID,
        run_id=adapter.run_id,
        worker_id=1,
        transport=transport,
        adapter=adapter,
        max_batches=500,
        max_comments=100_000,
        max_consecutive_empty=12,
        stalled_timeout_seconds=600,
        elapsed_timeout_seconds=900,
    )

    top_level_matches: list[dict] = []
    page_match_counts: dict[int, int] = {}
    page_summaries: list[dict] = []
    pending_reply_futures = set()
    timing_metrics = {
        "backpressure_wait_count": 0,
        "backpressure_wait_seconds": 0.0,
        "final_drain_wait_count": 0,
        "final_drain_wait_seconds": 0.0,
        "top_level_callback_seconds": 0.0,
        "final_reply_drain_seconds": 0.0,
    }
    reply_results: list[dict] = []
    reply_parent_missing_id: list[dict] = []
    reply_parent_jobs_suppressed_duplicates = 0
    reply_parent_states: dict[str, str] = {}
    reply_future_parent_ids = {}
    reply_parent_final_results: dict[str, dict] = {}
    reply_parent_ids_seen: set[str] = set()
    top_level_comment_ids: list[str] = []
    top_level_comment_ids_seen: set[str] = set()
    top_level_duplicate_id_occurrences = 0
    reply_jobs_scheduled = 0

    def collect_completed_reply_futures(
        *, block: bool = False, wait_reason: str = "backpressure"
    ) -> None:
        if block and pending_reply_futures:
            wait_started = time.monotonic()
            wait(pending_reply_futures, return_when=FIRST_COMPLETED)
            elapsed = time.monotonic() - wait_started
            timing_metrics[wait_reason + "_wait_count"] += 1
            timing_metrics[wait_reason + "_wait_seconds"] += elapsed
        completed = {future for future in pending_reply_futures if future.done()}
        for future in completed:
            pending_reply_futures.remove(future)
            reply_result = future.result()
            reply_results.append(reply_result)
            parent_id = reply_future_parent_ids.pop(future, None)
            if parent_id:
                reply_parent_final_results[parent_id] = reply_result
                if reply_result.get("error"):
                    # A later duplicate parent record may trigger another attempt.
                    reply_parent_states.pop(parent_id, None)
                else:
                    reply_parent_states[parent_id] = "complete"
    event_sequence = 0
    started_at = datetime.now(timezone.utc).isoformat()
    started_monotonic = time.monotonic()

    def inspect_top_level_comment(source_record: dict, reply_pool) -> bool:
        nonlocal event_sequence, reply_jobs_scheduled
        nonlocal reply_parent_jobs_suppressed_duplicates
        nonlocal top_level_duplicate_id_occurrences
        event_sequence += 1
        current_sequence = event_sequence
        page_number = paginator.metadata.batch_number + 1

        raw_text = source_record.get("text")
        comment_text = (
            raw_text if isinstance(raw_text, str)
            else str(raw_text or "")
        )
        matched_keywords = find_keyword_matches(comment_text)

        # Extract only the parent fields needed for reply discovery.
        # Full normalization is performed only for keyword matches.
        parent_id = _source_comment_id(source_record.get("cid"))
        if parent_id:
            top_level_comment_ids.append(parent_id)
            if parent_id in top_level_comment_ids_seen:
                top_level_duplicate_id_occurrences += 1
            else:
                top_level_comment_ids_seen.add(parent_id)
        reply_count = _source_reply_count(source_record)

        if matched_keywords:
            normalized = adapter.normalize_comment(VIDEO_ID, source_record)
            parent_id = normalized.get("comment_id") or parent_id
            top_level_matches.append({
                "event_sequence": current_sequence,
                "page_number": page_number,
                "source_type": "top_level",
                "reply_page_number": 0,
                "record_index": None,
                "matched_keywords": matched_keywords,
                "comment_id": normalized.get("comment_id"),
                "parent_comment_id": None,
                "text": comment_text,
                "normalized": normalized,
            })
            page_match_counts[page_number] = page_match_counts.get(page_number, 0) + 1

        if isinstance(reply_count, int) and reply_count > 0:
            if parent_id:
                # Repeated top-level pages can contain the same comment ID.
                # The reply endpoint is parent-ID scoped, so one complete crawl
                # is sufficient for that parent within this run.
                # Harvest completed jobs before deciding whether this duplicate
                # parent can be suppressed or should retry a failed collection.
                collect_completed_reply_futures()
                if not should_schedule_reply_parent(parent_id, reply_parent_states):
                    reply_parent_jobs_suppressed_duplicates += 1
                else:
                    # Bound outstanding futures without dropping any parent.
                    # Backpressure pauses top-level processing until a slot opens.
                    if len(pending_reply_futures) >= MAX_PENDING_REPLY_FUTURES:
                        collect_completed_reply_futures(block=True)
                    future = reply_pool.submit(
                        collect_parent_replies,
                        adapter=adapter,
                        token_manager=token_manager,
                        parent_comment_id=parent_id,
                        expected_reply_count=reply_count,
                        event_sequence=current_sequence,
                        parent_page_number=page_number,
                    )
                    pending_reply_futures.add(future)
                    reply_future_parent_ids[future] = parent_id
                    reply_parent_ids_seen.add(parent_id)
                    reply_jobs_scheduled += 1
            else:
                reply_parent_missing_id.append({
                    "event_sequence": current_sequence,
                    "page_number": page_number,
                    "reply_count": reply_count,
                })

        return True

    logging.info("Starting fixed target: %s", VIDEO_URL)
    logging.info("Keyword filters: %r (case-insensitive)", KEYWORDS)
    logging.info(
        "Reply collection: enabled, workers=%d, per-parent pagination sequential",
        REPLY_WORKERS,
    )

    def timed_inspect_top_level_comment(source_record: dict, reply_pool) -> bool:
        callback_started = time.monotonic()
        try:
            return inspect_top_level_comment(source_record, reply_pool)
        finally:
            timing_metrics["top_level_callback_seconds"] += (
                time.monotonic() - callback_started
            )

    # The top-level paginator remains sequential and retains its existing
    # cursor/terminal safeguards. A small reply pool overlaps independent
    # parent reply streams with top-level page fetching.
    with ThreadPoolExecutor(
        max_workers=REPLY_WORKERS,
        thread_name_prefix="reply-worker",
    ) as reply_pool:
        paginator_started = time.monotonic()
        result = paginator.run(
            initial_cursor=0,
            mstoken=token_manager.get_token,
            on_comment=lambda record: timed_inspect_top_level_comment(record, reply_pool),
            on_batch=lambda batch_info: record_page(
                batch_info, page_match_counts, page_summaries
            ),
        )

        timing_metrics["top_level_paginator_seconds"] = time.monotonic() - paginator_started
        drain_started = time.monotonic()
        while pending_reply_futures:
            collect_completed_reply_futures(block=True, wait_reason="final_drain")
        timing_metrics["final_reply_drain_seconds"] = time.monotonic() - drain_started

    final_reply_results = list(reply_parent_final_results.values())
    timing_metrics["top_level_callback_seconds"] = round(
        timing_metrics["top_level_callback_seconds"], 3
    )
    timing_metrics["backpressure_wait_seconds"] = round(
        timing_metrics["backpressure_wait_seconds"], 3
    )
    timing_metrics["final_reply_drain_seconds"] = round(
        timing_metrics["final_reply_drain_seconds"], 3
    )
    reply_matches = [
        match
        for reply_result in final_reply_results
        if not reply_result.get("error")
        for match in reply_result["matches"]
    ]
    reply_errors = [
        {
            "parent_comment_id": item["parent_comment_id"],
            "event_sequence": item["event_sequence"],
            "error": item["error"],
        }
        for item in final_reply_results
        if item.get("error")
    ]

    for item in reply_parent_missing_id:
        reply_errors.append({
            "parent_comment_id": None,
            "event_sequence": item["event_sequence"],
            "error": "Parent reports replies but has no usable comment ID",
        })

    all_matches = top_level_matches + reply_matches
    all_matches.sort(key=lambda item: (
        item["event_sequence"],
        0 if item["source_type"] == "top_level" else 1,
        item["reply_page_number"],
        item["record_index"] if item["record_index"] is not None else -1,
    ))

    finished_at = datetime.now(timezone.utc).isoformat()
    reply_pages_requested = sum(
        item["pages_requested"] for item in reply_results
    )
    reply_records_received = sum(
        item["records_received"] for item in reply_results
    )
    reply_collection_complete = (
        result.outcome == PaginatorOutcome.COMPLETE
        and not reply_errors
    )

    payload = {
        "test": "standalone_williamlast_krm_comment_reply_coverage_audit",
        "video_url": VIDEO_URL,
        "video_id": VIDEO_ID,
        "author": AUTHOR,
        "keywords": list(KEYWORDS),
        "matching_rule": "case-insensitive phrase substring after whitespace normalization",
        "collection_model": {
            "top_level_pagination": "sequential",
            "reply_collection": "bounded concurrent parent jobs; sequential within each parent",
            "reply_workers": REPLY_WORKERS,
            "max_pending_reply_futures": MAX_PENDING_REPLY_FUTURES,
            "max_reply_pages_per_parent": MAX_REPLY_PAGES_PER_PARENT,
            "comment_id_deduplication": "IDs are recorded for coverage metrics; matched output behaviour remains unchanged",
            "reply_parent_job_deduplication": (
                "suppress in-flight or successful parent crawls; retry after failure"
            ),
        },
        "started_at_utc": started_at,
        "finished_at_utc": finished_at,
        "elapsed_seconds": round(time.monotonic() - started_monotonic, 3),
        "timing_metrics": {
            **timing_metrics,
            **adapter.timing_snapshot(),
            "elapsed_seconds_before_json_write": round(
                time.monotonic() - started_monotonic, 3
            ),
            "interpretation": (
                "Adapter fetch durations are accumulated across calls and may overlap "
                "between reply workers; do not add them to wall-clock durations. "
                "Paginator duration includes top-level fetching, callbacks, backpressure, "
                "and terminal confirmation waits."
            ),
        },
        "request_metrics": {
            "top_level_pages_requested": result.metadata.batch_number,
            "reply_pages_requested": reply_pages_requested,
            "total_api_pages_requested": result.metadata.batch_number + reply_pages_requested,
        },
        "top_level_coverage": {
            "records_observed": adapter.top_level_records_received,
            "records_without_ids": adapter.top_level_records_without_ids,
            "records_with_ids": len(adapter.all_top_level_ids),
            "unique_comment_ids": len(set(adapter.all_top_level_ids)),
            "duplicate_id_occurrences": len(adapter.all_top_level_ids) - len(set(adapter.all_top_level_ids)),
            "comment_ids": list(dict.fromkeys(adapter.all_top_level_ids)),
        },
        "reply_parent_coverage": [
            {
                "parent_comment_id": item["parent_comment_id"],
                "expected_reply_count": item.get("expected_reply_count"),
                "records_received": item.get("records_received", 0),
                "unique_reply_count": item.get("unique_reply_count", 0),
                "unique_reply_ids": item.get("unique_reply_ids", []),
                "pages_requested": item.get("pages_requested", 0),
                "error": item.get("error"),
            }
            for item in final_reply_results
        ],
        "pagination_outcome": result.outcome.name,
        "pagination_stop_reason": result.metadata.stop_reason,
        "pagination_metrics": result.metadata.to_dict(),
        "pages": page_summaries,
        "reply_collection": {
            "complete": reply_collection_complete,
            "parents_scheduled": len(reply_parent_ids_seen),
            "jobs_scheduled": reply_jobs_scheduled,
            "duplicate_parent_jobs_suppressed": reply_parent_jobs_suppressed_duplicates,
            "parents_failed": len(reply_errors),
            "reply_pages_requested": reply_pages_requested,
            "reply_records_received": reply_records_received,
            "matching_replies_retained": len(reply_matches),
            "errors": reply_errors,
        },
        "top_level_matches_retained": len(top_level_matches),
        "reply_matches_retained": len(reply_matches),
        "total_matches_retained": len(all_matches),
        "comments": all_matches,
    }

    output_path = OUTPUT_DIR / (
        "williams_krm_coverage_audit_"
        + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + ".json"
    )
    temporary_path = output_path.with_suffix(".json.tmp")
    temporary_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(output_path)

    logging.info(
        "Finished: top_level_outcome=%s, top_pages=%d, top_records=%d, "
        "top_matches=%d, reply_parents=%d, reply_pages=%d, reply_records=%d, "
        "reply_matches=%d, reply_errors=%d, total_matches=%d",
        result.outcome.name,
        len(page_summaries),
        result.metadata.records_received,
        len(top_level_matches),
        len(reply_parent_ids_seen),
        reply_pages_requested,
        reply_records_received,
        len(reply_matches),
        len(reply_errors),
        len(all_matches),
    )
    logging.info("Coverage audit JSON: %s", output_path)

    return 0 if reply_collection_complete else 2


def record_page(
    batch_info: dict,
    page_match_counts: dict[int, int],
    page_summaries: list[dict],
) -> None:
    page_number = batch_info["batch_number"]
    matches_on_page = page_match_counts.get(page_number, 0)
    page_summaries.append({
        "page_number": page_number,
        "requested_cursor": batch_info["requested_cursor"],
        "next_cursor": batch_info["next_cursor"],
        "records_received": batch_info["records_received"],
        "keyword_matches_retained": matches_on_page,
    })
    logging.info(
        "Top-level page %d: received=%d, retained_matches=%d, cursor=%s -> %s",
        page_number,
        batch_info["records_received"],
        matches_on_page,
        batch_info["requested_cursor"],
        batch_info["next_cursor"],
    )


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("Interrupted by user.", file=sys.stderr)
        raise SystemExit(130)
