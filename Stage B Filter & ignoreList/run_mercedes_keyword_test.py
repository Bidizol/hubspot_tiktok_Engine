"""Standalone, single-video keyword-first test with concurrent reply collection.

This runner deliberately does not import or call the production pipeline,
campaign database, Supabase, HubSpot, Stage A, or Stage C.
Only keyword-matching comments are retained in memory and written to test_output/.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import sys
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import config
from comment_paginator import CommentPaginator, PaginationStop, PaginatorOutcome
from comment_schema import safe_source_payload
from ignore_list_store import IgnoreListStore
from run_checkpoint import RunCheckpoint
from http_transport import HTTPTransport
from platform_adapters import TikTokAdapter
from token_manager import TokenManager


# Fixed isolated test target: William Last KRM.
CAMPAIGN_NAME = "William Last KRM"
VIDEO_URL = "https://www.tiktok.com/@williamlast_krm/video/7721630935023635732"
VIDEO_ID = "7721630935023635732"
KEYWORDS = ("William", "bye", "😂", "i love")
AUTHOR = "williamlast_krm"
CAMPAIGN_SLUG = "william_last_krm"

# One top-level request can run alongside at most two reply requests.
# Each worker paginates one parent's replies sequentially.
REPLY_WORKERS = 2
MAX_REPLY_PAGES_PER_PARENT = 500
MAX_REPLY_PARENT_JOBS = 10_000
RUN_TOTAL_TIMEOUT_SECONDS = 3_600

OUTPUT_DIR = Path(__file__).resolve().parent / "test_output"
QUARANTINE_DIR = OUTPUT_DIR / "quarantine"
IGNORE_LIST_PATH = OUTPUT_DIR / f"ignore_list_{VIDEO_ID}_{CAMPAIGN_SLUG}.json"
IGNORE_LIST_DB_PATH = OUTPUT_DIR / "ignore_list.sqlite3"
RUN_CHECKPOINT_PATH = OUTPUT_DIR / f"run_checkpoint_{VIDEO_ID}.json"
RUN_LOCK_PATH = OUTPUT_DIR / f"run_{VIDEO_ID}.lock"


def acquire_run_lock(lock_path: Path, *, run_id: str, pid: int | None = None, hostname: str | None = None) -> dict:
    """Create an exclusive per-video lock; never steal an existing lock."""
    metadata = {
        "schema_version": 1,
        "video_id": VIDEO_ID,
        "run_id": run_id,
        "pid": os.getpid() if pid is None else pid,
        "hostname": socket.gethostname() if hostname is None else hostname,
        "started_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    encoded = (json.dumps(metadata, sort_keys=True) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    descriptor = os.open(str(lock_path), flags, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            os.close(descriptor)
        except OSError:
            pass
        try:
            lock_path.unlink()
        except OSError:
            pass
        raise
    return metadata


def release_run_lock(lock_path: Path, run_id: str) -> bool:
    """Remove only a lock still owned by this run; refuse to remove replacements."""
    try:
        current = json.loads(lock_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, json.JSONDecodeError):
        logging.error("Run lock is unreadable; leaving it in place: %s", lock_path)
        return False
    if not isinstance(current, dict) or current.get("run_id") != run_id:
        logging.error("Run lock ownership changed; leaving it in place: %s", lock_path)
        return False
    try:
        lock_path.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        logging.exception("Could not release run lock: %s", lock_path)
        return False

def load_ignore_ids() -> set[str]:
    """Load this video's keyword-scoped IDs, importing the legacy JSON once."""
    store = IgnoreListStore(
        db_path=IGNORE_LIST_DB_PATH,
        video_id=VIDEO_ID,
        keywords=KEYWORDS,
        legacy_json_path=IGNORE_LIST_PATH,
    )
    return store.load_ids()


def save_ignore_ids(comment_ids: set[str]) -> None:
    """Atomically merge matching IDs after a complete collection."""
    store = IgnoreListStore(
        db_path=IGNORE_LIST_DB_PATH,
        video_id=VIDEO_ID,
        keywords=KEYWORDS,
        legacy_json_path=IGNORE_LIST_PATH,
    )
    store.merge_ids(comment_ids)


def validate_fixed_target() -> None:
    parsed = urlsplit(VIDEO_URL)
    match = re.fullmatch(r"/@([^/]+)/video/(\d+)", parsed.path)
    if parsed.scheme != "https" or parsed.hostname != "www.tiktok.com":
        raise ValueError("The test target must be a valid public TikTok video URL.")
    if not match or match.group(1) != AUTHOR or match.group(2) != VIDEO_ID:
        raise ValueError("The fixed TikTok URL, author, and video ID do not match.")
    if not KEYWORDS or any(not isinstance(keyword, str) or not keyword.strip() for keyword in KEYWORDS):
        raise ValueError("At least one non-empty keyword, phrase, or sentence is required.")


def find_keyword_matches(comment_text: str) -> list[str]:
    """Match words, phrases, sentences, or emoji as literal substrings.

    Matching is Unicode-normalized, case-insensitive, and whitespace-tolerant.
    Punctuation and emoji remain literal; no regex syntax is required.
    """
    import unicodedata

    normalized_text = " ".join(
        unicodedata.normalize("NFKC", comment_text).split()
    ).casefold()
    return [
        keyword for keyword in KEYWORDS
        if " ".join(unicodedata.normalize("NFKC", keyword).split()).casefold()
        in normalized_text
    ]


def parse_has_more(value: object) -> bool:
    """Parse TikTok's boolean/integer/string has_more values strictly."""
    if value is True or (isinstance(value, int) and not isinstance(value, bool) and value == 1):
        return True
    if value is False or (isinstance(value, int) and not isinstance(value, bool) and value == 0):
        return False
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true"}:
            return True
        if normalized in {"0", "false"}:
            return False
    raise ValueError("Reply API returned invalid has_more metadata")


def parse_next_cursor(value: object, current_cursor: int) -> int:
    """Accept only a strictly advancing, non-negative TikTok reply cursor."""
    if isinstance(value, bool):
        raise ValueError("Reply API returned an invalid cursor")
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if (
        not isinstance(value, int)
        or value < 0
        or value <= current_cursor
        or value > (2 ** 63) - 1
    ):
        raise ValueError("Reply API cursor did not advance")
    return value


def parse_reported_reply_total(value: object) -> int | None:
    """Normalize the optional reply total without trusting malformed values."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("Reply API returned an invalid reported total")
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if not isinstance(value, int) or value < 0:
        raise ValueError("Reply API returned an invalid reported total")
    return value


def reply_count_diagnostic(
    parent_reply_count: int | None,
    observed_reply_records: int,
    endpoint_reported_total: int | None,
) -> dict:
    """Compare independent reply-count signals without treating drift as failure."""
    parent_delta = (
        observed_reply_records - parent_reply_count
        if parent_reply_count is not None else None
    )
    endpoint_delta = (
        observed_reply_records - endpoint_reported_total
        if endpoint_reported_total is not None else None
    )
    parent_endpoint_delta = (
        endpoint_reported_total - parent_reply_count
        if endpoint_reported_total is not None and parent_reply_count is not None
        else None
    )
    mismatches = []
    if parent_delta not in (None, 0):
        mismatches.append("parent_reply_count_vs_observed")
    if endpoint_delta not in (None, 0):
        mismatches.append("endpoint_reported_total_vs_observed")
    if parent_endpoint_delta not in (None, 0):
        mismatches.append("parent_reply_count_vs_endpoint_total")
    return {
        "parent_reported_reply_count": parent_reply_count,
        "endpoint_reported_total": endpoint_reported_total,
        "observed_reply_records": observed_reply_records,
        "parent_count_minus_observed": (
            parent_reply_count - observed_reply_records
            if parent_reply_count is not None else None
        ),
        "endpoint_total_minus_observed": (
            endpoint_reported_total - observed_reply_records
            if endpoint_reported_total is not None else None
        ),
        "endpoint_total_minus_parent_count": parent_endpoint_delta,
        "mismatch": bool(mismatches),
        "mismatch_reasons": mismatches,
        "interpretation": "diagnostic_only_counts_may_change_or_be_inconsistent",
    }


def collect_parent_replies(
    *,
    adapter: TikTokAdapter,
    token_manager: TokenManager,
    parent_comment_id: str,
    event_sequence: int,
    parent_page_number: int,
    expected_reply_count: int | None = None,
    deadline_monotonic: float | None = None,
) -> dict:
    """Collect a parent's replies without trusting has_more=False over page data.

    TikTok can return records while provisionally reporting has_more=False.
    Such a page is not terminal: continue only when its cursor advances.
    A reported total beyond the current offset is also evidence that another
    page may exist. Never guess a cursor when the API omits or repeats it.
    """
    cursor = 0
    seen_cursors = {cursor}
    pages_requested = 0
    records_received = 0
    missing_comment_ids = 0
    malformed_records: list[dict] = []
    max_reported_total: int | None = None
    matches: list[dict] = []

    try:
        for reply_page_number in range(1, MAX_REPLY_PAGES_PER_PARENT + 1):
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                return {
                    "parent_comment_id": parent_comment_id,
                    "event_sequence": event_sequence,
                    "pages_requested": pages_requested,
                    "records_received": records_received,
                    "reported_total": max_reported_total,
                    "expected_reply_count": expected_reply_count,
                    "reply_count_diagnostics": reply_count_diagnostic(
                        expected_reply_count, records_received, max_reported_total
                    ),
                    "final_cursor": cursor,
                    "missing_comment_ids": missing_comment_ids,
                    "malformed_records": malformed_records,
                    "outcome": "DEFERRED",
                    "matches": matches,
                    "error": "run_total_time_limit_reached",
                }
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

            reported_total = parse_reported_reply_total(batch.get("reported_total"))
            if reported_total is not None:
                max_reported_total = (
                    reported_total if max_reported_total is None
                    else max(max_reported_total, reported_total)
                )

            records_received += len(records)
            for record_index, source_record in enumerate(records):
                if not isinstance(source_record, dict):
                    malformed_records.append({
                        "reply_page_number": reply_page_number,
                        "record_index": record_index,
                        "reason": "comment_record_not_object",
                        "record": safe_source_payload(source_record),
                    })
                    continue
                if not adapter.is_comment_record(source_record):
                    malformed_records.append({
                        "reply_page_number": reply_page_number,
                        "record_index": record_index,
                        "reason": "unrecognized_comment_schema",
                        "record": safe_source_payload(source_record),
                    })
                    continue
                if not adapter.has_minimum_content(source_record):
                    malformed_records.append({
                        "reply_page_number": reply_page_number,
                        "record_index": record_index,
                        "reason": "comment_text_missing_or_invalid",
                        "record": safe_source_payload(source_record),
                    })
                    continue
                if not adapter.has_comment_id(source_record):
                    missing_comment_ids += 1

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
                    "raw_record": source_record,
                })

            has_more = parse_has_more(batch.get("has_more", 0))
            should_continue = (
                has_more
                or bool(records)
                or (
                    max_reported_total is not None
                    and max_reported_total > cursor
                )
            )

            if not should_continue:
                return {
                    "parent_comment_id": parent_comment_id,
                    "event_sequence": event_sequence,
                    "pages_requested": pages_requested,
                    "records_received": records_received,
                    "reported_total": max_reported_total,
                    "expected_reply_count": expected_reply_count,
                    "reply_count_diagnostics": reply_count_diagnostic(
                        expected_reply_count, records_received, max_reported_total
                    ),
                    "final_cursor": cursor,
                    "missing_comment_ids": missing_comment_ids,
                    "malformed_records": malformed_records,
                    "outcome": "COMPLETE",
                    "matches": matches,
                    "error": None,
                }

            # A non-empty page with has_more=False is still data, not a
            # terminal page. It must provide a valid advancing cursor.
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
            "event_sequence": event_sequence,
            "pages_requested": pages_requested,
            "records_received": records_received,
            "reported_total": max_reported_total,
            "expected_reply_count": expected_reply_count,
            "reply_count_diagnostics": reply_count_diagnostic(
                expected_reply_count, records_received, max_reported_total
            ),
            "final_cursor": cursor,
            "missing_comment_ids": missing_comment_ids,
            "malformed_records": malformed_records,
            "outcome": "FAILED",
            "matches": matches,
            "error": f"{type(error).__name__}: {error}",
        }


def append_quarantine_record(
    path: Path, *, video_id: str, source_type: str, record: object, reason: str
) -> None:
    """Append one credential-scrubbed malformed record as JSONL."""
    entry = {
        "schema_version": 1,
        "video_id": video_id,
        "source_type": source_type,
        "reason": reason,
        "record": safe_source_payload(record),
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        handle.flush()


def ensure_reply_job_capacity(reply_parent_jobs: list[dict]) -> None:
    """Stop top-level pagination before retaining more than the bounded reply queue."""
    if len(reply_parent_jobs) >= MAX_REPLY_PARENT_JOBS:
        raise PaginationStop("max_reply_parent_jobs_reached")


def collection_is_complete(
    pagination_outcome: PaginatorOutcome,
    reply_errors: list[dict],
    malformed_rejected: int,
    malformed_quarantined: int,
) -> bool:
    """A completed scan must also have clean, successfully quarantined input."""
    return (
        pagination_outcome == PaginatorOutcome.COMPLETE
        and not reply_errors
        and malformed_rejected == 0
        and malformed_quarantined == malformed_rejected
    )


def main() -> int:
    """Serialize runs for this video before reading or changing its Ignore List."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    run_id = "william-last-krm-" + uuid.uuid4().hex
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    try:
        acquire_run_lock(RUN_LOCK_PATH, run_id=run_id)
    except FileExistsError:
        try:
            existing = json.loads(RUN_LOCK_PATH.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                owner = "pid={0} host={1} started_at_utc={2} run_id={3}".format(
                    existing.get("pid"), existing.get("hostname"),
                    existing.get("started_at_utc"), existing.get("run_id"),
                )
            else:
                owner = "unrecognized lock metadata"
        except Exception:
            owner = "lock metadata unreadable"
        logging.error(
            "Another run may already own this video lock (%s). "
            "No scraping or Ignore List access was started. "
            "Verify the recorded process is no longer running before manual lock removal.",
            owner,
        )
        return 3
    except OSError:
        logging.exception("Could not acquire per-video run lock; refusing to start.")
        return 3

    try:
        return _main_locked(run_id)
    finally:
        if not release_run_lock(RUN_LOCK_PATH, run_id):
            logging.error("Run finished but its lock was not safely released: %s", RUN_LOCK_PATH)


def _main_locked(run_id: str) -> int:
    run_deadline = time.monotonic() + RUN_TOTAL_TIMEOUT_SECONDS
    validate_fixed_target()
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    QUARANTINE_DIR.mkdir(parents=True, exist_ok=True)
    checkpoint_store = RunCheckpoint(
        path=RUN_CHECKPOINT_PATH,
        video_id=VIDEO_ID,
        keywords=KEYWORDS,
    )
    checkpoint = checkpoint_store.load()
    if checkpoint is not None and checkpoint.get("status") == "finalizing":
        final_ids = checkpoint.get("final_new_ids")
        final_output = Path(checkpoint.get("final_output_path", ""))
        if (
            not isinstance(final_ids, list)
            or any(not isinstance(value, str) or not value for value in final_ids)
            or not final_output.is_file()
        ):
            raise ValueError("Finalizing checkpoint is incomplete; refusing to alter the Ignore List")
        save_ignore_ids(set(final_ids))
        checkpoint_store.clear()
        logging.info(
            "Recovered final Ignore List commit from checkpoint; output=%s new_ids=%d",
            final_output, len(final_ids),
        )
        return 0
    if checkpoint is None:
        run_started = datetime.now(timezone.utc)
        quarantine_path = QUARANTINE_DIR / (
            "william_last_krm_malformed_" + run_started.strftime("%Y%m%dT%H%M%SZ") + ".jsonl"
        )
        checkpoint = {
            "status": "top_level",
            "started_at_utc": run_started.isoformat(),
            "quarantine_file": str(quarantine_path),
            "malformed_quarantined": 0,
            "top_level_matches": [],
            "page_summaries": [],
            "reply_parent_jobs": [],
            "reply_parent_missing_id": [],
            "completed_reply_results": [],
            "quarantined_reply_sequences": [],
            "event_sequence": 0,
            "paginator_state": None,
            "top_level_complete": False,
        }
        checkpoint_store.save(checkpoint)
        logging.info("Created new run checkpoint: %s", RUN_CHECKPOINT_PATH)
    else:
        logging.warning(
            "Resuming saved run checkpoint: status=%s top_level_complete=%s "
            "saved_top_level_matches=%d saved_reply_results=%d",
            checkpoint.get("status"),
            checkpoint.get("top_level_complete"),
            len(checkpoint["top_level_matches"]),
            len(checkpoint["completed_reply_results"]),
        )

    quarantine_path = Path(checkpoint["quarantine_file"])
    malformed_quarantined = int(checkpoint.get("malformed_quarantined", 0))
    top_level_matches = list(checkpoint["top_level_matches"])
    page_summaries = list(checkpoint.get("page_summaries", []))
    reply_parent_jobs = list(checkpoint["reply_parent_jobs"])
    reply_parent_missing_id = list(checkpoint.get("reply_parent_missing_id", []))
    reply_results = list(checkpoint["completed_reply_results"])
    quarantined_reply_sequences = set(checkpoint.get("quarantined_reply_sequences", []))
    event_sequence = int(checkpoint.get("event_sequence", 0))
    started_at = checkpoint["started_at_utc"]

    def save_checkpoint(*, paginator_state=None, top_level_complete=None):
        if paginator_state is not None:
            checkpoint["paginator_state"] = paginator_state
        if top_level_complete is not None:
            checkpoint["top_level_complete"] = bool(top_level_complete)
        checkpoint.update({
            "status": "replies" if checkpoint.get("top_level_complete") else "top_level",
            "started_at_utc": started_at,
            "quarantine_file": str(quarantine_path),
            "malformed_quarantined": malformed_quarantined,
            "top_level_matches": top_level_matches,
            "page_summaries": page_summaries,
            "reply_parent_jobs": reply_parent_jobs,
            "reply_parent_missing_id": reply_parent_missing_id,
            "completed_reply_results": reply_results,
            "quarantined_reply_sequences": sorted(quarantined_reply_sequences),
            "event_sequence": event_sequence,
        })
        checkpoint_store.save(checkpoint)

    def quarantine_top_level_comment(record: object, reason: str) -> None:
        nonlocal malformed_quarantined
        append_quarantine_record(
            quarantine_path, video_id=VIDEO_ID, source_type="top_level",
            record=record, reason=reason,
        )
        malformed_quarantined += 1

    ignored_ids_before_run = load_ignore_ids()
    logging.info("Persistent Ignore List loaded: %d IDs", len(ignored_ids_before_run))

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
    adapter = TikTokAdapter(
        transport=transport,
        video_id=VIDEO_ID,
        run_id=run_id,
    )
    paginator = CommentPaginator(
        video_id=VIDEO_ID,
        run_id=adapter.run_id,
        worker_id=1,
        transport=transport,
        adapter=adapter,
        max_batches=500,
        max_comments=10_000,
        max_consecutive_empty=12,
        stalled_timeout_seconds=600,
        elapsed_timeout_seconds=min(900, max(1, run_deadline - time.monotonic())),
    )


    def inspect_top_level_comment(source_record: dict) -> bool:
        nonlocal event_sequence
        event_sequence += 1
        current_sequence = event_sequence
        page_number = paginator.metadata.batch_number + 1

        raw_text = source_record.get("text")
        comment_text = (
            raw_text if isinstance(raw_text, str)
            else str(raw_text or "")
        )
        matched_keywords = find_keyword_matches(comment_text)

        # Normalize once for the parent event. The normalized reply_count
        # determines whether a reply job is needed.
        normalized = adapter.normalize_comment(VIDEO_ID, source_record)

        if matched_keywords:
            top_level_matches.append({
                "event_sequence": current_sequence,
                "page_number": page_number,
                "source_type": "top_level",
                "reply_page_number": 0,
                "record_index": 0,
                "matched_keywords": matched_keywords,
                "comment_id": normalized.get("comment_id"),
                "parent_comment_id": None,
                "text": comment_text,
                "normalized": normalized,
                "raw_record": source_record,
            })

        reply_count = normalized.get("reply_count")
        if isinstance(reply_count, int) and reply_count > 0:
            ensure_reply_job_capacity(reply_parent_jobs)
            parent_id = normalized.get("comment_id")
            if parent_id:
                # Queue the parent durably; reply requests start after top-level
                # pagination so a page checkpoint never races reply workers.
                reply_parent_jobs.append({
                    "event_sequence": current_sequence,
                    "parent_comment_id": parent_id,
                    "parent_page_number": page_number,
                    "expected_reply_count": reply_count,
                })
            else:
                reply_parent_missing_id.append({
                    "event_sequence": current_sequence,
                    "page_number": page_number,
                    "reply_count": reply_count,
                })

        return True

    logging.info("Starting campaign: %s | %s", CAMPAIGN_NAME, VIDEO_URL)
    logging.info("Keyword filters: %r (case-insensitive)", KEYWORDS)
    logging.info(
        "Reply collection: enabled, workers=%d, per-parent pagination sequential",
        REPLY_WORKERS,
    )

    # Resume from the last durable page boundary. Replies are queued during
    # top-level pagination, then collected and checkpointed parent-by-parent.
    saved_paginator_state = checkpoint.get("paginator_state")
    initial_cursor = (
        int(saved_paginator_state["cursor"])
        if isinstance(saved_paginator_state, dict) else 0
    )

    def checkpoint_page(batch_info: dict) -> None:
        record_page(batch_info, top_level_matches, page_summaries)
        if batch_info.get("page_truncated"):
            logging.warning(
                "Page reached the configured comment cap; keeping the previous "
                "durable checkpoint instead of saving a partial page."
            )
            return
        save_checkpoint(paginator_state=batch_info["resume_state"])

    result = paginator.run(
        initial_cursor=initial_cursor,
        mstoken=token_manager.get_token,
        on_comment=inspect_top_level_comment,
        on_batch=checkpoint_page,
        on_malformed_comment=quarantine_top_level_comment,
        resume_state=saved_paginator_state,
    )
    if result.outcome == PaginatorOutcome.COMPLETE:
        save_checkpoint(top_level_complete=True)

    if result.outcome == PaginatorOutcome.COMPLETE:
        completed_reply_sequences = {
            item.get("event_sequence") for item in reply_results
            if item.get("outcome") == "COMPLETE"
        }
        pending_reply_jobs = [
            item for item in reply_parent_jobs
            if item["event_sequence"] not in completed_reply_sequences
        ]

        pending_iter = iter(pending_reply_jobs)
        with ThreadPoolExecutor(
            max_workers=REPLY_WORKERS,
            thread_name_prefix="reply-worker",
        ) as reply_pool:
            in_flight = {}
            exhausted = False
            while in_flight or not exhausted:
                remaining = run_deadline - time.monotonic()
                while not exhausted and len(in_flight) < REPLY_WORKERS and remaining > 0:
                    try:
                        job = next(pending_iter)
                    except StopIteration:
                        exhausted = True
                        break
                    future = reply_pool.submit(
                        collect_parent_replies,
                        adapter=adapter,
                        token_manager=token_manager,
                        parent_comment_id=job["parent_comment_id"],
                        event_sequence=job["event_sequence"],
                        parent_page_number=job["parent_page_number"],
                        expected_reply_count=job.get("expected_reply_count"),
                        deadline_monotonic=run_deadline,
                    )
                    in_flight[future] = job
                    remaining = run_deadline - time.monotonic()

                if not in_flight:
                    break
                remaining = max(0.0, run_deadline - time.monotonic())
                done, _ = wait(
                    tuple(in_flight),
                    timeout=remaining,
                    return_when=FIRST_COMPLETED,
                )
                if not done:
                    logging.warning(
                        "Run time budget reached; leaving unscheduled reply jobs "
                        "in the checkpoint."
                    )
                    break

                for future in done:
                    job = in_flight.pop(future)
                    try:
                        reply_result = future.result()
                    except Exception as worker_error:
                        reply_result = {
                            "parent_comment_id": job["parent_comment_id"],
                            "event_sequence": job["event_sequence"],
                            "pages_requested": 0,
                            "records_received": 0,
                            "reported_total": None,
                            "expected_reply_count": job.get("expected_reply_count"),
                            "reply_count_diagnostics": reply_count_diagnostic(
                                job.get("expected_reply_count"), 0, None
                            ),
                            "final_cursor": 0,
                            "missing_comment_ids": 0,
                            "malformed_records": [],
                            "outcome": "FAILED",
                            "matches": [],
                            "error": f"{type(worker_error).__name__}: {worker_error}",
                        }
                    reply_results[:] = [
                        item for item in reply_results
                        if item.get("event_sequence") != reply_result.get("event_sequence")
                    ]
                    reply_results.append(reply_result)
                    save_checkpoint()

            # Drain only the at-most-two already-running requests. Each worker
            # checks the shared deadline before starting another reply page.
            for future, job in list(in_flight.items()):
                try:
                    reply_result = future.result()
                except Exception as worker_error:
                    reply_result = {
                        "parent_comment_id": job["parent_comment_id"],
                        "event_sequence": job["event_sequence"],
                        "pages_requested": 0,
                        "records_received": 0,
                        "reported_total": None,
                        "expected_reply_count": job.get("expected_reply_count"),
                        "reply_count_diagnostics": reply_count_diagnostic(
                            job.get("expected_reply_count"), 0, None
                        ),
                        "final_cursor": 0,
                        "missing_comment_ids": 0,
                        "malformed_records": [],
                        "outcome": "FAILED",
                        "matches": [],
                        "error": f"{type(worker_error).__name__}: {worker_error}",
                    }
                reply_results[:] = [
                    item for item in reply_results
                    if item.get("event_sequence") != reply_result.get("event_sequence")
                ]
                reply_results.append(reply_result)
                save_checkpoint()

    else:
        logging.warning(
            "Top-level pagination is incomplete; reply jobs remain queued in the checkpoint."
        )

    reply_matches = [
        match
        for reply_result in reply_results
        for match in reply_result["matches"]
    ]
    reply_malformed_records = [
        {
            "parent_comment_id": item["parent_comment_id"],
            "event_sequence": item["event_sequence"],
            **malformed,
        }
        for item in reply_results
        for malformed in item.get("malformed_records", [])
    ]
    for reply_result in reply_results:
        sequence = reply_result["event_sequence"]
        if sequence in quarantined_reply_sequences:
            continue
        quarantine_succeeded = True
        for malformed in reply_result.get("malformed_records", []):
            try:
                append_quarantine_record(
                    quarantine_path, video_id=VIDEO_ID, source_type="reply",
                    record=malformed["record"], reason=malformed["reason"],
                )
                malformed_quarantined += 1
            except Exception:
                quarantine_succeeded = False
                logging.exception("Failed to quarantine malformed reply record")
                break
        if quarantine_succeeded and reply_result.get("malformed_records"):
            quarantined_reply_sequences.add(sequence)
            save_checkpoint()
    reply_errors = [
        {
            "parent_comment_id": item["parent_comment_id"],
            "event_sequence": item["event_sequence"],
            "error": item["error"],
        }
        for item in reply_results
        if item["error"]
    ]
    completed_reply_sequences = {
        item.get("event_sequence") for item in reply_results
        if item.get("outcome") == "COMPLETE"
    }
    errored_reply_sequences = {
        item.get("event_sequence") for item in reply_errors
    }
    for job in reply_parent_jobs:
        sequence = job["event_sequence"]
        if sequence not in completed_reply_sequences and sequence not in errored_reply_sequences:
            reply_errors.append({
                "parent_comment_id": job["parent_comment_id"],
                "event_sequence": sequence,
                "error": "reply_job_not_completed_within_run_budget",
            })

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
        item["record_index"],
    ))

    # Ignore IDs from earlier completed runs only. Repeated IDs within this
    # run remain in the output, preserving the baseline test's semantics.
    new_matches = [
        item for item in all_matches
        if not item.get("comment_id")
        or str(item["comment_id"]) not in ignored_ids_before_run
    ]
    existing_matches_ignored = len(all_matches) - len(new_matches)
    new_ids = {
        str(item["comment_id"])
        for item in new_matches
        if item.get("comment_id")
    }
    updated_ignore_ids = ignored_ids_before_run | new_ids

    finished_at = datetime.now(timezone.utc).isoformat()
    reply_pages_requested = sum(
        item["pages_requested"] for item in reply_results
    )
    reply_records_received = sum(
        item["records_received"] for item in reply_results
    )
    reply_count_diagnostics = [
        {
            "parent_comment_id": item["parent_comment_id"],
            "event_sequence": item["event_sequence"],
            **item["reply_count_diagnostics"],
        }
        for item in reply_results
    ]
    reply_count_mismatches = [
        item for item in reply_count_diagnostics if item["mismatch"]
    ]
    reply_expected_counts_known = [
        item["expected_reply_count"] for item in reply_results
        if item.get("expected_reply_count") is not None
    ]
    reply_endpoint_totals_known = [
        item["reported_total"] for item in reply_results
        if item.get("reported_total") is not None
    ]
    pagination_complete = result.outcome == PaginatorOutcome.COMPLETE
    malformed_rejected = result.metadata.malformed_rejected + len(reply_malformed_records)
    missing_comment_ids = result.metadata.missing_comment_ids + sum(
        item.get("missing_comment_ids", 0) for item in reply_results
    )
    if malformed_quarantined != malformed_rejected:
        logging.error(
            "Malformed quarantine count mismatch: rejected=%d quarantined=%d",
            malformed_rejected, malformed_quarantined,
        )
    data_integrity_complete = (
        malformed_rejected == 0 and malformed_quarantined == malformed_rejected
    )
    reply_collection_complete = (
        pagination_complete and not reply_errors and not reply_malformed_records
    )
    collection_complete = collection_is_complete(
        result.outcome, reply_errors, malformed_rejected, malformed_quarantined
    )

    payload = {
        "test": "standalone_campaign_keyword_filter_with_replies",
        "campaign_name": CAMPAIGN_NAME,
        "video_url": VIDEO_URL,
        "video_id": VIDEO_ID,
        "author": AUTHOR,
        "keywords": list(KEYWORDS),
        "matching_rule": "Unicode NFKC-normalized, case-insensitive literal substring; whitespace normalized; supports words, phrases, sentences, and emoji",
        "collection_model": {
            "top_level_pagination": "sequential",
            "reply_collection": "concurrent across parent comments; sequential within each parent",
            "reply_workers": REPLY_WORKERS,
            "max_reply_pages_per_parent": MAX_REPLY_PAGES_PER_PARENT,
            "comment_id_deduplication_within_run": False,
            "persistent_ignore_list": str(IGNORE_LIST_DB_PATH),
        },
        "started_at_utc": started_at,
        "finished_at_utc": finished_at,
        "pagination_outcome": result.outcome.name,
        "pagination_stop_reason": result.metadata.stop_reason,
        "pagination_metrics": result.metadata.to_dict(),
        "collection_complete": collection_complete,
        "data_quality": {
            "integrity_complete": data_integrity_complete,
            "malformed_records_rejected": malformed_rejected,
            "top_level_malformed_records_rejected": result.metadata.malformed_rejected,
            "malformed_records_quarantined": malformed_quarantined,
            "malformed_reply_records_rejected": len(reply_malformed_records),
            "missing_comment_ids": missing_comment_ids,
            "quarantine_file": str(quarantine_path) if malformed_quarantined else None,
        },
        "pages": page_summaries,
        "reply_collection": {
            "complete": reply_collection_complete,
            "parents_scheduled": len(reply_parent_jobs),
            "parents_failed": len(reply_errors),
            "reply_pages_requested": reply_pages_requested,
            "reply_records_received": reply_records_received,
            "matching_replies_retained": len(reply_matches),
            "count_diagnostics": {
                "parents_with_known_parent_reply_count": len(reply_expected_counts_known),
                "sum_of_parent_reported_reply_counts": sum(reply_expected_counts_known),
                "parents_with_known_endpoint_reported_total": len(reply_endpoint_totals_known),
                "sum_of_endpoint_reported_totals": sum(reply_endpoint_totals_known),
                "parents_with_count_mismatch": len(reply_count_mismatches),
                "mismatch_is_collection_failure": False,
                "per_parent": reply_count_diagnostics,
            },
            "errors": reply_errors,
        },
        "top_level_matching_records_seen": len(top_level_matches),
        "reply_matching_records_seen": len(reply_matches),
        "matching_records_seen": len(all_matches),
        "reply_malformed_records": len(reply_malformed_records),
        "ignore_list_ids_loaded": len(ignored_ids_before_run),
        "existing_matching_records_ignored": existing_matches_ignored,
        "new_matching_records_retained": len(new_matches),
        "new_unique_matching_ids": len(new_ids),
        "ignore_list_total_ids_after_run": len(updated_ignore_ids) if collection_complete else len(ignored_ids_before_run),
        "ignore_list_updated": collection_complete,
        "total_matches_retained": len(new_matches),
        "comments": new_matches,
    }

    output_path = OUTPUT_DIR / (
        "william_last_krm_keyword_matches_with_replies_"
        + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + ".json"
    )
    temporary_path = output_path.with_suffix(".json.tmp")
    temporary_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(output_path)

    if collection_complete:
        checkpoint["status"] = "finalizing"
        checkpoint["final_new_ids"] = sorted(new_ids)
        checkpoint["final_output_path"] = str(output_path)
        checkpoint_store.save(checkpoint)
        save_ignore_ids(updated_ignore_ids)
        logging.info(
            "Ignore List updated: loaded=%d, ignored=%d, new_ids=%d, total=%d",
            len(ignored_ids_before_run),
            existing_matches_ignored,
            len(new_ids),
            len(updated_ignore_ids),
        )
        checkpoint_store.clear()
        logging.info("Completed run checkpoint removed: %s", RUN_CHECKPOINT_PATH)
    else:
        logging.warning(
            "Collection incomplete; Ignore List was not updated. "
            "pagination_complete=%s reply_errors=%d malformed_records=%d",
            pagination_complete, len(reply_errors), malformed_rejected,
        )

    logging.info(
        "Finished: top_level_outcome=%s, top_pages=%d, top_records=%d, "
        "top_matches=%d, reply_parents=%d, reply_pages=%d, reply_records=%d, "
        "reply_matches=%d, reply_errors=%d, reply_count_mismatches=%d, total_matches=%d",
        result.outcome.name,
        len(page_summaries),
        result.metadata.records_received,
        len(top_level_matches),
        len(reply_parent_jobs),
        reply_pages_requested,
        reply_records_received,
        len(reply_matches),
        len(reply_errors),
        len(reply_count_mismatches),
        len(all_matches),
    )
    logging.info("Combined matched-only JSON: %s", output_path)

    return 0 if collection_complete else 2


def record_page(
    batch_info: dict,
    top_level_matches: list[dict],
    page_summaries: list[dict],
) -> None:
    page_number = batch_info["batch_number"]
    matches_on_page = sum(
        1 for item in top_level_matches
        if item["page_number"] == page_number
    )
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
