"""Standalone, single-video keyword-first test for Mercedes-Benz.

This runner deliberately does not import or call the production pipeline,
campaign database, Supabase, HubSpot, Stage A, or Stage C.
Only matching comments are retained in memory and written to test_output/.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import config
from comment_paginator import CommentPaginator, PaginatorOutcome
from http_transport import HTTPTransport
from platform_adapters import TikTokAdapter
from token_manager import TokenManager


# Fixed test scope: do not accept a campaign list or alternate URL.
VIDEO_URL = "https://www.tiktok.com/@mercedesbenz/video/7702012029770550560"
VIDEO_ID = "7702012029770550560"
KEYWORDS = ("how much",)
AUTHOR = "mercedesbenz"
OUTPUT_DIR = Path(__file__).resolve().parent / "test_output"
MAX_REPLY_PAGES_PER_PARENT = 100


def validate_fixed_target() -> None:
    parsed = urlsplit(VIDEO_URL)
    match = re.fullmatch(r"/@mercedesbenz/video/(\d+)", parsed.path)
    if parsed.scheme != "https" or parsed.hostname != "www.tiktok.com":
        raise ValueError("The fixed target must remain the Mercedes-Benz TikTok URL.")
    if not match or match.group(1) != VIDEO_ID:
        raise ValueError("The fixed URL and video ID do not match.")


def find_keyword_matches(comment_text: str) -> list[str]:
    """Return configured phrases found in a comment, ignoring case/whitespace."""
    normalized_text = " ".join(comment_text.split()).casefold()
    return [
        keyword for keyword in KEYWORDS
        if " ".join(keyword.split()).casefold() in normalized_text
    ]


def get_reply_count(source_record: dict) -> int:
    """Read the parent comment's reply count using TikTok's known field names."""
    raw_count = source_record.get("reply_comment_total")
    if raw_count is None:
        raw_count = source_record.get("reply_count", 0)
    try:
        return max(0, int(raw_count or 0))
    except (TypeError, ValueError):
        return 0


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
        run_id="mercedes-how-much-" + uuid.uuid4().hex,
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

    matched_comments: list[dict] = []
    page_summaries: list[dict] = []
    reply_parent_ids: list[str] = []
    reply_metrics = {
        "parents_found": 0,
        "parents_attempted": 0,
        "pages_requested": 0,
        "api_records_received": 0,
        "matches_retained": 0,
        "parent_errors": 0,
        "page_limit_reached": 0,
    }
    started_at = datetime.now(timezone.utc).isoformat()

    def inspect_comment(source_record: dict) -> bool:
        # Called for top-level comments as each page is processed. True means
        # the valid API record was processed, not necessarily retained.
        raw_text = source_record.get("text")
        comment_text = raw_text if isinstance(raw_text, str) else str(raw_text or "")
        page_number = paginator.metadata.batch_number + 1

        parent_id = source_record.get("cid")
        if parent_id not in (None, "") and get_reply_count(source_record) > 0:
            # Keep the parent traversal list in source order. No comment-ID
            # deduplication is performed in this experiment.
            reply_parent_ids.append(str(parent_id))

        matched_keywords = find_keyword_matches(comment_text)
        if matched_keywords:
            normalized = adapter.normalize_comment(VIDEO_ID, source_record)
            matched_comments.append({
                "collection_type": "top_level",
                "page_number": page_number,
                "parent_comment_id": None,
                "reply_page_number": None,
                "matched_keywords": matched_keywords,
                "comment_id": normalized.get("comment_id"),
                "text": comment_text,
                "normalized": normalized,
                "raw_record": source_record,
            })
        return True

    def record_page(batch_info: dict) -> None:
        page_number = batch_info["batch_number"]
        matches_on_page = sum(
            1 for item in matched_comments
            if item["collection_type"] == "top_level"
            and item["page_number"] == page_number
        )
        page_summaries.append({
            "collection_type": "top_level",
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

    def collect_replies() -> None:
        """Fetch replies separately for each top-level parent with replies."""
        reply_metrics["parents_found"] = len(reply_parent_ids)
        logging.info(
            "Starting separate reply pass: %d parent comments have replies",
            len(reply_parent_ids),
        )

        for parent_index, parent_id in enumerate(reply_parent_ids, start=1):
            reply_metrics["parents_attempted"] += 1
            reply_cursor = 0
            seen_cursors: set[int] = set()
            parent_failed = False

            logging.info(
                "Reply parent %d/%d: parent_comment_id=%s",
                parent_index, len(reply_parent_ids), parent_id,
            )

            for page_index in range(MAX_REPLY_PAGES_PER_PARENT):
                try:
                    batch = adapter.fetch_reply_page(
                        parent_comment_id=parent_id,
                        cursor=reply_cursor,
                        token=token_manager.get_token(),
                    )
                except Exception as error:
                    logging.warning(
                        "Reply request failed for parent %s: %s",
                        parent_id, type(error).__name__,
                    )
                    reply_metrics["parent_errors"] += 1
                    parent_failed = True
                    break

                if not isinstance(batch, dict) or batch.get("error"):
                    error_value = batch.get("error") if isinstance(batch, dict) else "invalid_response"
                    logging.warning(
                        "Reply API error for parent %s: %s",
                        parent_id, error_value,
                    )
                    reply_metrics["parent_errors"] += 1
                    parent_failed = True
                    break

                replies = batch.get("comments")
                if not isinstance(replies, list):
                    logging.warning(
                        "Reply response had no valid comments list for parent %s",
                        parent_id,
                    )
                    reply_metrics["parent_errors"] += 1
                    parent_failed = True
                    break

                reply_metrics["pages_requested"] += 1
                reply_metrics["api_records_received"] += len(replies)
                reply_page_number = page_index + 1
                matches_on_page = 0

                for reply in replies:
                    if not isinstance(reply, dict):
                        continue

                    raw_text = reply.get("text")
                    comment_text = raw_text if isinstance(raw_text, str) else str(raw_text or "")
                    matched_keywords = find_keyword_matches(comment_text)
                    if not matched_keywords:
                        continue

                    normalized = adapter.normalize_comment(VIDEO_ID, reply)
                    matched_comments.append({
                        "collection_type": "reply",
                        "page_number": None,
                        "parent_comment_id": parent_id,
                        "reply_page_number": reply_page_number,
                        "matched_keywords": matched_keywords,
                        "comment_id": normalized.get("comment_id"),
                        "text": comment_text,
                        "normalized": normalized,
                        "raw_record": reply,
                    })
                    matches_on_page += 1
                    reply_metrics["matches_retained"] += 1

                page_summaries.append({
                    "collection_type": "reply",
                    "parent_comment_id": parent_id,
                    "page_number": reply_page_number,
                    "requested_cursor": reply_cursor,
                    "next_cursor": batch.get("next_cursor"),
                    "records_received": len(replies),
                    "keyword_matches_retained": matches_on_page,
                })
                logging.info(
                    "Reply page %d for parent %s: received=%d, retained_matches=%d",
                    reply_page_number, parent_id, len(replies), matches_on_page,
                )

                if batch.get("has_more") not in (True, 1, "1"):
                    break

                next_cursor = batch.get("next_cursor")
                try:
                    next_cursor = int(next_cursor)
                except (TypeError, ValueError):
                    logging.warning(
                        "Reply pagination returned an invalid cursor for parent %s",
                        parent_id,
                    )
                    reply_metrics["parent_errors"] += 1
                    parent_failed = True
                    break

                if next_cursor <= reply_cursor or next_cursor in seen_cursors:
                    logging.warning(
                        "Reply pagination cursor stalled for parent %s: %s -> %s",
                        parent_id, reply_cursor, next_cursor,
                    )
                    reply_metrics["parent_errors"] += 1
                    parent_failed = True
                    break

                seen_cursors.add(reply_cursor)
                reply_cursor = next_cursor
            else:
                logging.warning(
                    "Reply pagination safety limit (%d pages) reached for parent %s",
                    MAX_REPLY_PAGES_PER_PARENT, parent_id,
                )
                reply_metrics["page_limit_reached"] += 1
                reply_metrics["parent_errors"] += 1
                parent_failed = True

            if parent_failed:
                continue

    logging.info("Starting fixed target: %s", VIDEO_URL)
    logging.info("Keyword filters: %r (case-insensitive)", KEYWORDS)

    result = paginator.run(
        initial_cursor=0,
        mstoken=token_manager.get_token,
        on_comment=inspect_comment,
        on_batch=record_page,
    )

    # TikTok replies use a separate endpoint and an independent cursor for
    # every parent. This pass runs only after top-level pagination completes.
    collect_replies()

    finished_at = datetime.now(timezone.utc).isoformat()
    top_level_matches = sum(
        1 for item in matched_comments if item["collection_type"] == "top_level"
    )
    reply_matches = sum(
        1 for item in matched_comments if item["collection_type"] == "reply"
    )
    payload = {
        "test": "standalone_mercedes_benz_keyword_filter_with_replies",
        "video_url": VIDEO_URL,
        "video_id": VIDEO_ID,
        "author": AUTHOR,
        "keywords": list(KEYWORDS),
        "matching_rule": "case-insensitive phrase substring after whitespace normalization",
        "reply_collection": {
            "enabled": True,
            "endpoint": "/api/comment/list/reply/",
            "max_pages_per_parent": MAX_REPLY_PAGES_PER_PARENT,
            "deduplication": False,
            "metrics": reply_metrics,
        },
        "started_at_utc": started_at,
        "finished_at_utc": finished_at,
        "pagination_outcome": result.outcome.name,
        "pagination_stop_reason": result.metadata.stop_reason,
        "pagination_metrics": result.metadata.to_dict(),
        "top_level_matches_retained": top_level_matches,
        "reply_matches_retained": reply_matches,
        "total_matches_retained": len(matched_comments),
        "pages": page_summaries,
        "comments": matched_comments,
    }

    output_path = OUTPUT_DIR / (
        "mercedes_benz_how_much_"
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
        "Finished: outcome=%s, top_level_pages=%d, top_level_api_records=%d, "
        "top_level_matches=%d, reply_pages=%d, reply_records=%d, "
        "reply_matches=%d, total_matches=%d, reply_parent_errors=%d",
        result.outcome.name,
        result.metadata.batch_number,
        result.metadata.records_received,
        top_level_matches,
        reply_metrics["pages_requested"],
        reply_metrics["api_records_received"],
        reply_matches,
        len(matched_comments),
        reply_metrics["parent_errors"],
    )
    logging.info("Matched-only JSON: %s", output_path)

    return 0 if result.outcome == PaginatorOutcome.COMPLETE else 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("Interrupted by user.", file=sys.stderr)
        raise SystemExit(130)
