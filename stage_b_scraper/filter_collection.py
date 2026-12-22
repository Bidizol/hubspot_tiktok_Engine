"""Standalone, single-video keyword-first test with concurrent reply collection.

This runner deliberately does not import or call the production pipeline,
campaign database, Supabase, HubSpot, Stage A, or Stage C.
Only keyword-matching comments are retained in memory and written to test_output/.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import config
from comment_paginator import CommentPaginator, PaginatorOutcome
from http_transport import HTTPTransport
from platform_adapters import TikTokAdapter
from token_manager import TokenManager


# Runtime campaign context is supplied by the SQLite integration runner.
VIDEO_URL = ""
VIDEO_ID = ""
KEYWORDS = ()
AUTHOR = ""
IGNORE_IDS: set[str] = set()

# One top-level request can run alongside at most two reply requests.
# Each worker paginates one parent's replies sequentially.
REPLY_WORKERS = 2
MAX_REPLY_PAGES_PER_PARENT = 500

OUTPUT_DIR = Path(__file__).resolve().parent / "test_output"


def validate_fixed_target() -> None:
    parsed = urlsplit(VIDEO_URL)
    match = re.fullmatch(r"/@([^/]+)/video/(\d+)", parsed.path)
    if parsed.scheme != "https" or parsed.hostname != "www.tiktok.com":
        raise ValueError("Campaign URL must be a public https://www.tiktok.com video URL.")
    if not match or match.group(1).casefold() != AUTHOR.casefold() or match.group(2) != VIDEO_ID:
        raise ValueError("Campaign URL, author and video ID do not match.")


def find_keyword_matches(comment_text: str) -> list[str]:
    """Return configured phrases found in a comment, ignoring case/whitespace."""
    normalized_text = " ".join(comment_text.split()).casefold()
    return [
        keyword for keyword in KEYWORDS
        if " ".join(keyword.split()).casefold() in normalized_text
    ]


def parse_has_more(value: object) -> bool:
    """Parse TikTok's boolean/integer/string has_more values strictly."""
    if value is True or (isinstance(value, int) and not isinstance(value, bool) and value == 1):
        return True
    if value is False or (isinstance(value, int) and not isinstance(value, bool) and value == 0):
        return False
    if isinstance(value, str) and value.strip() in {"1", "true", "True"}:
        return True
    if isinstance(value, str) and value.strip() in {"0", "false", "False", ""}:
        return False
    raise ValueError("Reply API returned invalid has_more metadata")


def parse_next_cursor(value: object, current_cursor: int) -> int:
    if isinstance(value, bool):
        raise ValueError("Reply API returned an invalid cursor")
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if not isinstance(value, int) or value <= current_cursor:
        raise ValueError("Reply API cursor did not advance")
    return value


def collect_parent_replies(
    *,
    adapter: TikTokAdapter,
    token_manager: TokenManager,
    parent_comment_id: str,
    event_sequence: int,
    parent_page_number: int,
) -> dict:
    """Fetch every reply page for one parent, sequentially and independently."""
    cursor = 0
    seen_cursors = {cursor}
    pages_requested = 0
    records_received = 0
    matches: list[dict] = []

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

                if str(normalized.get("comment_id") or "") not in IGNORE_IDS:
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
            if not has_more:
                return {
                    "parent_comment_id": parent_comment_id,
                    "event_sequence": event_sequence,
                    "pages_requested": pages_requested,
                    "records_received": records_received,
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
            "event_sequence": event_sequence,
            "pages_requested": pages_requested,
            "records_received": records_received,
            "matches": matches,
            "error": f"{type(error).__name__}: {error}",
        }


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
    adapter = TikTokAdapter(
        transport=transport,
        video_id=VIDEO_ID,
        run_id="galaxy-s26-ultra-samsung-" + uuid.uuid4().hex,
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
        elapsed_timeout_seconds=900,
    )

    top_level_matches: list[dict] = []
    page_summaries: list[dict] = []
    reply_futures = []
    reply_parent_missing_id: list[dict] = []
    event_sequence = 0
    started_at = datetime.now(timezone.utc).isoformat()

    def inspect_top_level_comment(source_record: dict, reply_pool) -> bool:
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

        if matched_keywords and str(normalized.get("comment_id") or "") not in IGNORE_IDS:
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
            parent_id = normalized.get("comment_id")
            if parent_id:
                # Submit immediately. Reply workers run while the main
                # paginator fetches and processes subsequent top-level pages.
                reply_futures.append(reply_pool.submit(
                    collect_parent_replies,
                    adapter=adapter,
                    token_manager=token_manager,
                    parent_comment_id=parent_id,
                    event_sequence=current_sequence,
                    parent_page_number=page_number,
                ))
            else:
                reply_parent_missing_id.append({
                    "event_sequence": current_sequence,
                    "page_number": page_number,
                    "reply_count": reply_count,
                })

        return True

    logging.info("Starting campaign target: %s", VIDEO_URL)
    logging.info("Keyword filters: %r (case-insensitive)", KEYWORDS)
    logging.info(
        "Reply collection: enabled, workers=%d, per-parent pagination sequential",
        REPLY_WORKERS,
    )

    # The top-level paginator remains sequential and retains its existing
    # cursor/terminal safeguards. A small reply pool overlaps independent
    # parent reply streams with top-level page fetching.
    with ThreadPoolExecutor(
        max_workers=REPLY_WORKERS,
        thread_name_prefix="reply-worker",
    ) as reply_pool:
        result = paginator.run(
            initial_cursor=0,
            mstoken=token_manager.get_token,
            on_comment=lambda record: inspect_top_level_comment(record, reply_pool),
            on_batch=lambda batch_info: record_page(
                batch_info, top_level_matches, page_summaries
            ),
        )

        reply_results = [
            future.result()
            for future in as_completed(reply_futures)
        ]

    reply_matches = [
        match
        for reply_result in reply_results
        for match in reply_result["matches"]
    ]
    reply_errors = [
        {
            "parent_comment_id": item["parent_comment_id"],
            "event_sequence": item["event_sequence"],
            "error": item["error"],
        }
        for item in reply_results
        if item["error"]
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
        item["record_index"],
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
        "collection": "stage_b_filter_ignorelist",
        "video_url": VIDEO_URL,
        "video_id": VIDEO_ID,
        "author": AUTHOR,
        "keywords": list(KEYWORDS),
        "matching_rule": "case-insensitive phrase substring after whitespace normalization",
        "collection_model": {
            "top_level_pagination": "sequential",
            "reply_collection": "concurrent across parent comments; sequential within each parent",
            "reply_workers": REPLY_WORKERS,
            "max_reply_pages_per_parent": MAX_REPLY_PAGES_PER_PARENT,
            "comment_id_deduplication": False,
        },
        "started_at_utc": started_at,
        "finished_at_utc": finished_at,
        "pagination_outcome": result.outcome.name,
        "pagination_stop_reason": result.metadata.stop_reason,
        "pagination_metrics": result.metadata.to_dict(),
        "pages": page_summaries,
        "reply_collection": {
            "complete": reply_collection_complete,
            "parents_scheduled": len(reply_futures),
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
        "campaign_" + VIDEO_ID + "_with_replies_"
        + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        + "_" + uuid.uuid4().hex[:8] + ".json"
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
        len(reply_futures),
        reply_pages_requested,
        reply_records_received,
        len(reply_matches),
        len(reply_errors),
        len(all_matches),
    )
    logging.info("Combined matched-only JSON: %s", output_path)

    return 0 if reply_collection_complete else 2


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




def run_campaign(
    *,
    video_url: str,
    video_id: str,
    author: str,
    keywords: tuple[str, ...],
    ignore_ids: set[str],
    output_dir: Path,
) -> tuple[int, dict, Path]:
    """Run the unchanged TikTok collection flow for one SQLite campaign."""
    global VIDEO_URL, VIDEO_ID, AUTHOR, KEYWORDS, IGNORE_IDS, OUTPUT_DIR
    VIDEO_URL = video_url
    VIDEO_ID = str(video_id)
    AUTHOR = author
    KEYWORDS = tuple(keywords)
    IGNORE_IDS = {str(value) for value in ignore_ids}
    OUTPUT_DIR = output_dir
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    before = set(OUTPUT_DIR.glob("campaign_*_with_replies_*.json"))
    exit_code = main()
    after = sorted(
        (path for path in OUTPUT_DIR.glob("campaign_*_with_replies_*.json") if path not in before),
        key=lambda path: path.stat().st_mtime_ns,
    )
    if not after:
        raise RuntimeError("Filter scraper did not produce its campaign JSON result")
    result_path = after[-1]
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    return exit_code, payload, result_path

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("Interrupted by user.", file=sys.stderr)
        raise SystemExit(130)
