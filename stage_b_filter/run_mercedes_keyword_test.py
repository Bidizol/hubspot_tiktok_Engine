"""Standalone, single-video keyword-first test for Galaxy S26 Ultra.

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
VIDEO_URL = "https://www.tiktok.com/@techlunar/video/7687260350688857377"
VIDEO_ID = "7687260350688857377"
KEYWORDS = ("Samsung",)
AUTHOR = "techlunar"
OUTPUT_DIR = Path(__file__).resolve().parent / "test_output"


def validate_fixed_target() -> None:
    parsed = urlsplit(VIDEO_URL)
    match = re.fullmatch(r"/@techlunar/video/(\d+)", parsed.path)
    if parsed.scheme != "https" or parsed.hostname != "www.tiktok.com":
        raise ValueError("The fixed target must remain the Galaxy S26 Ultra TikTok URL.")
    if not match or match.group(1) != VIDEO_ID:
        raise ValueError("The fixed URL and video ID do not match.")


def find_keyword_matches(comment_text: str) -> list[str]:
    """Return configured phrases found in a comment, ignoring case/whitespace."""
    normalized_text = " ".join(comment_text.split()).casefold()
    return [
        keyword for keyword in KEYWORDS
        if " ".join(keyword.split()).casefold() in normalized_text
    ]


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

    matched_comments: list[dict] = []
    page_summaries: list[dict] = []
    started_at = datetime.now(timezone.utc).isoformat()

    def inspect_comment(source_record: dict) -> bool:
        # Called as each fetched page is processed. True means the valid API
        # record was processed, not retained. This keeps pagination progress
        # separate from matches, so nonmatching pages cannot stop pagination.
        raw_text = source_record.get("text")
        comment_text = raw_text if isinstance(raw_text, str) else str(raw_text or "")
        page_number = paginator.metadata.batch_number + 1

        matched_keywords = find_keyword_matches(comment_text)
        if matched_keywords:
            normalized = adapter.normalize_comment(VIDEO_ID, source_record)
            matched_comments.append({
                "page_number": page_number,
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
            "Page %d: received=%d, retained_matches=%d, cursor=%s -> %s",
            page_number,
            batch_info["records_received"],
            matches_on_page,
            batch_info["requested_cursor"],
            batch_info["next_cursor"],
        )

    logging.info("Starting fixed target: %s", VIDEO_URL)
    logging.info("Keyword filters: %r (case-insensitive)", KEYWORDS)

    result = paginator.run(
        initial_cursor=0,
        mstoken=token_manager.get_token,
        on_comment=inspect_comment,
        on_batch=record_page,
    )

    finished_at = datetime.now(timezone.utc).isoformat()
    payload = {
        "test": "standalone_galaxy_s26_ultra_keyword_filter",
        "video_url": VIDEO_URL,
        "video_id": VIDEO_ID,
        "author": AUTHOR,
        "keywords": list(KEYWORDS),
        "matching_rule": "case-insensitive phrase substring after whitespace normalization",
        "started_at_utc": started_at,
        "finished_at_utc": finished_at,
        "pagination_outcome": result.outcome.name,
        "pagination_stop_reason": result.metadata.stop_reason,
        "pagination_metrics": result.metadata.to_dict(),
        "pages": page_summaries,
        "total_matches_retained": len(matched_comments),
        "comments": matched_comments,
    }

    output_path = OUTPUT_DIR / (
        "galaxy_s26_ultra_samsung_"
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
        "Finished: outcome=%s, pages=%d, API records=%d, matches=%d",
        result.outcome.name,
        len(page_summaries),
        result.metadata.records_received,
        len(matched_comments),
    )
    logging.info("Matched-only JSON: %s", output_path)

    return 0 if result.outcome == PaginatorOutcome.COMPLETE else 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("Interrupted by user.", file=sys.stderr)
        raise SystemExit(130)
