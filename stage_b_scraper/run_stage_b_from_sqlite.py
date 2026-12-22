#!/usr/bin/env python3
"""Run Stage B sequentially and persist each scrape into its Stage A campaign file."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import uuid
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ignore_list_store import load_processed_comment_ids
from keyword_matching import matching_keywords, parse_keywords

STAGE_B_DIR = ROOT / "stage_b_scraper"
if str(STAGE_B_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE_B_DIR))

import config
from cache_safety import load_cache_safe, save_and_load_cache_safe
from comment_paginator import CommentPaginator, PaginationStop, PaginatorOutcome
from comment_schema import safe_source_payload
from recovery_budget import RecoveryBudget
from http_transport import HTTPTransport
from platform_adapters import TikTokAdapter
from reply_paginator import collect_reply_pages
from token_manager import TokenManager

DEFAULT_DB = ROOT / "stage_a_comment_count" / "tiktok_metrics.db"
CONTENT_DIR = ROOT / "Content"
VIDEO_PATH = re.compile(r"(?:^|/)@([^/]+)/video/([0-9]+)(?:/|$)")
RAW_COLLECTION_MIN_COMMENTS = 10_000
RAW_COLLECTION_MAX_COMMENTS = 25_000
RAW_COLLECTION_HEADROOM = 1.15


def raw_collection_comment_limit(public_count: int) -> int:
    """Bound collection by public count with configured headroom."""
    count = int(public_count or 0)
    if count < 0:
        raise ValueError("public_count cannot be negative")
    return min(
        RAW_COLLECTION_MAX_COMMENTS,
        max(RAW_COLLECTION_MIN_COMMENTS, math.ceil(count * RAW_COLLECTION_HEADROOM)),
    )



def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def safe_path_component(value, label: str) -> str:
    value = str(value if value is not None else "")
    if not value or value in (".", "..") or any(ch in value for ch in ("/", "\\", "\x00")):
        raise ValueError(f"Unsafe {label}: {value!r}")
    return value


def campaign_output_path(campaign) -> Path:
    portal_id = safe_path_component(campaign["portal_id"], "portal_id")
    name = safe_path_component(campaign["name"], "campaign name")
    portal_dir = CONTENT_DIR / portal_id
    if CONTENT_DIR.is_symlink() or (CONTENT_DIR.exists() and not CONTENT_DIR.is_dir()):
        raise RuntimeError(f"Content root is not a safe directory: {CONTENT_DIR}")
    if portal_dir.is_symlink() or (portal_dir.exists() and not portal_dir.is_dir()):
        raise RuntimeError(f"Campaign portal path is not a safe directory: {portal_dir}")
    path = portal_dir / f"{name}.json"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise RuntimeError(f"Campaign output is not a regular file: {path}")
    return path


def parse_video_target(url: str) -> tuple[str, str]:
    parsed = urlparse(url)
    match = VIDEO_PATH.search(parsed.path)
    if not match:
        raise ValueError("Campaign URL is not a supported TikTok /@author/video/ID URL")
    author = unquote(match.group(1)).strip()
    video_id = match.group(2).strip()
    if not author or not video_id.isdigit():
        raise ValueError("TikTok URL does not contain a valid author and video ID")
    return video_id, author


def require_schema(conn: sqlite3.Connection) -> None:
    """Validate the migrated schema without performing runtime DDL."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(campaigns_sync)")}
    required = {
        "campaign_id", "portal_id", "name", "url", "keywords", "expire_date", "status", "deleted_at",
        "removed_at", "total_comments_count", "scrape_status",
        "last_scraped_public_count", "scrape_error",
        "scraped_comment_count", "scrape_output_file",
        "stage_c_status", "stage_c_error",
    }
    missing = sorted(required - existing)
    if missing:
        raise RuntimeError(
            "campaigns_sync is missing required columns: "
            + ", ".join(missing)
            + ". Run stage_a_comment_count/migrate_sqlite.py --db <database> --apply first."
        )
    required_ignore_tables = {"ignore_list_scopes", "ignore_list_comment_ids"}
    existing_tables = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    missing_ignore_tables = sorted(required_ignore_tables - existing_tables)
    if missing_ignore_tables:
        raise RuntimeError(
            "SQLite Ignore List schema is missing: " + ", ".join(missing_ignore_tables)
            + ". Apply stage_a_comment_count/migrate_sqlite.py --apply (schema v3)."
        )


def filter_new_matching_comments(
    comments: list[dict], keywords: list[str], ignored_ids: set[str]
) -> tuple[list[dict], dict[str, int]]:
    """Keep keyword matches not already processed; preserve duplicates in this run."""
    if not keywords:
        raise ValueError("Campaign has no valid configured keywords")
    retained: list[dict] = []
    matched_count = 0
    ignored_count = 0
    unmatched_count = 0
    missing_id_count = 0
    for index, comment in enumerate(comments):
        if not isinstance(comment, dict):
            raise ValueError(f"Scraper returned a non-object comment at index {index}")
        text = comment.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"Scraper returned a comment with invalid text at index {index}")
        if not matching_keywords(text, keywords):
            unmatched_count += 1
            continue
        matched_count += 1
        raw_id = comment.get("comment_id")
        comment_id = str(raw_id).strip() if raw_id is not None else ""
        if not comment_id:
            missing_id_count += 1
        elif comment_id in ignored_ids:
            ignored_count += 1
            continue
        # Do not add IDs to a per-run set: duplicate records within this
        # collection intentionally retain the experimental behaviour.
        retained.append(comment)
    return retained, {
        "comments_received": len(comments),
        "keyword_matches": matched_count,
        "already_processed_excluded": ignored_count,
        "keyword_unmatched_excluded": unmatched_count,
        "matching_comments_missing_id": missing_id_count,
        "new_matching_records_retained": len(retained),
    }


def load_queue(conn: sqlite3.Connection, limit: int = 0, force_campaign_id: str | None = None):
    base_sql = """
        SELECT campaign_id, portal_id, name, url, keywords, total_comments_count, scrape_status
          FROM campaigns_sync
         WHERE removed_at IS NULL
           AND deleted_at IS NULL
           AND lower(trim(COALESCE(status, ''))) = 'active'
    """
    if force_campaign_id:
        # Forced test mode is exclusive: never add unrelated pending campaigns.
        rows = list(conn.execute(
            base_sql + " AND campaign_id = ? ORDER BY portal_id, url, campaign_id",
            (force_campaign_id,),
        ))
    else:
        rows = list(conn.execute(
            base_sql + " AND scrape_status IN ('pending', 'failed') "
                       "ORDER BY portal_id, url, campaign_id"
        ))
    return rows[:limit] if limit > 0 else rows


def update_campaign(conn, campaign_id, status, error=None, last_scraped_count=None,
                    scraped_comment_count=None, output_file=None):
    conn.execute(
        """
        UPDATE campaigns_sync
           SET scrape_status = ?,
               scrape_error = ?,
               last_scraped_public_count =
                   CASE WHEN ? IS NULL THEN last_scraped_public_count ELSE ? END,
               scraped_comment_count =
                   CASE WHEN ? IS NULL THEN scraped_comment_count ELSE ? END,
               scrape_output_file =
                   CASE WHEN ? IS NULL THEN scrape_output_file ELSE ? END,
               stage_c_status =
                   CASE WHEN ? IS NULL THEN stage_c_status ELSE 'pending' END,
               stage_c_error =
                   CASE WHEN ? IS NULL THEN stage_c_error ELSE NULL END
         WHERE campaign_id = ?
        """,
        (
            status, error,
            last_scraped_count, last_scraped_count,
            scraped_comment_count, scraped_comment_count,
            output_file, output_file,
            output_file, output_file,
            campaign_id,
        ),
    )
    conn.commit()


def persist_incremental_pagination_report(
    campaign,
    video_id: str,
    run_id: str,
    target_public_count: int,
    diagnostic: dict,
) -> str:
    """Persist aggregate ordering evidence only; never store comment content or IDs."""
    report_dir = STAGE_B_DIR / "incremental_pagination_reports"
    report_dir.mkdir(parents=True, exist_ok=True)
    filename = (
        f"{safe_path_component(campaign['portal_id'], 'portal_id')}_"
        f"{safe_path_component(campaign['campaign_id'], 'campaign_id')}_"
        f"{safe_path_component(run_id, 'run_id')}.json"
    )
    destination = report_dir / filename
    payload = {
        "created_at_utc": now_utc(),
        "run_id": run_id,
        "portal_id": str(campaign["portal_id"]),
        "campaign_id": str(campaign["campaign_id"]),
        "video_id": str(video_id),
        "target_public_count": int(target_public_count),
        "diagnostic": diagnostic,
    }
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{filename}.", suffix=".tmp", dir=str(report_dir)
    )
    temporary_path = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, destination)
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise
    return str(destination)


def persist_campaign_json(source_payload: dict | str | Path, campaign, video_id: str,
                          target_public_count: int) -> tuple[str, int]:
    """Atomically replace the campaign's one authoritative JSON from in-memory results.

    A path remains accepted for backwards-compatible tests/tools, but production
    passes the scraper result directly and does not create a second export file.
    """
    if isinstance(source_payload, dict):
        payload = {"comments": source_payload.get("comments")}
    elif isinstance(source_payload, (str, Path)):
        source_path = Path(source_payload)
        if not source_path.is_file():
            raise FileNotFoundError(f"Scraper JSON output is missing: {source_path}")
        with source_path.open("r", encoding="utf-8") as stream:
            loaded_payload = json.load(stream)
        payload = {"comments": loaded_payload.get("comments")} if isinstance(loaded_payload, dict) else None
    else:
        raise TypeError("Scraper result must be an in-memory dictionary or JSON file path")

    comments = payload.get("comments") if isinstance(payload, dict) else None
    if not isinstance(comments, list):
        raise ValueError("Scraper result must contain a top-level comments array")
    for item in comments:
        if not isinstance(item, dict) or str(item.get("video_id", "")) != str(video_id):
            raise ValueError("Scraper JSON contains an invalid comment or mismatched video ID")

    destination = campaign_output_path(campaign)
    if not destination.exists():
        raise FileNotFoundError(
            f"Stage A placeholder is missing; refusing to create a campaign file from Stage B: {destination}"
        )

    campaign_identity = {
        "campaign_id": str(campaign["campaign_id"]),
        "portal_id": str(campaign["portal_id"]),
        "name": str(campaign["name"]),
    }
    if destination.stat().st_size > 0:
        try:
            with destination.open("r", encoding="utf-8") as stream:
                existing_payload = json.load(stream)
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise RuntimeError(
                f"Existing campaign JSON is non-empty but not valid JSON; refusing overwrite: {destination}"
            ) from error
        existing_identity = existing_payload.get("_campaign", {}) if isinstance(existing_payload, dict) else {}
        if any(str(existing_identity.get(key, "")) != value for key, value in campaign_identity.items()):
            raise RuntimeError(
                f"Existing campaign JSON is not owned by this campaign; refusing overwrite: {destination}"
            )

    payload["_campaign"] = {
        **campaign_identity,
        "video_id": str(video_id),
        "public_count_at_scrape": int(target_public_count),
        "scraped_at_utc": now_utc(),
    }

    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=str(destination.parent)
    )
    temporary_path = Path(temporary_name)
    try:
        try:
            os.chmod(temporary_path, 0o600)
        except OSError:
            pass
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        # The pipeline/Stage A locks serialize lifecycle changes while this
        # atomic replacement populates or refreshes the verified campaign file.
        os.replace(temporary_path, destination)
        if os.name != "nt":
            directory_fd = os.open(str(destination.parent), os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise

    # Verify the final file before allowing SQLite to mark the scrape complete.
    with destination.open("r", encoding="utf-8") as stream:
        verified = json.load(stream)
    if verified.get("_campaign", {}).get("campaign_id") != campaign_identity["campaign_id"]:
        raise RuntimeError("Campaign JSON verification failed after write")
    if not isinstance(verified.get("comments"), list):
        raise RuntimeError("Campaign JSON verification failed: comments array missing")
    return str(destination), len(verified["comments"])


def acquire_standalone_locks():
    handles = []
    lock_paths = [
        ROOT / "pipeline.lock",
        ROOT / "stage_a_comment_count" / "run_stage_a.lock",
    ]
    try:
        for lock_path in lock_paths:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(lock_path, "a+")
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                handle.close()
                raise RuntimeError(f"Cannot start standalone Stage B; lock is busy: {lock_path}")
            handles.append(handle)
        return handles
    except Exception:
        for handle in reversed(handles):
            handle.close()
        raise


def append_quarantine_record(path: Path, *, video_id: str, source_type: str,
                            record: object, reason: str) -> None:
    """Persist a credential-scrubbed malformed record without retaining an archive."""
    entry = {
        "schema_version": 1,
        "video_id": str(video_id),
        "source_type": source_type,
        "reason": reason,
        "record": safe_source_payload(record),
    }
    encoded = json.dumps(entry, ensure_ascii=False, default=str) + "\n"
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(encoded)
        handle.flush()


def _stage_c_comment(match: dict, video_id: str) -> dict:
    """Convert the standalone match envelope to Stage C's existing comment contract."""
    normalized = dict(match["normalized"])
    normalized.update({
        "video_id": str(video_id),
        "comment_id": match.get("comment_id"),
        "parent_comment_id": match.get("parent_comment_id"),
        "text": match["text"],
        "matched_keywords": list(match["matched_keywords"]),
        "source_type": match["source_type"],
        "event_sequence": match["event_sequence"],
        "raw_record": safe_source_payload(match.get("raw_record")),
    })
    return normalized


def collect_campaign_with_filter_ignorelist(
    campaign, video_id: str, author: str, keywords: list[str],
    ignored_ids: set[str], target_count: int, cache_dir: Path, run_id: str,
) -> tuple[list[dict], dict]:
    """Run the standalone paginator/reply logic using SQLite campaign scope."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    quarantine_dir = cache_dir / "quarantine"
    quarantine_dir.mkdir(parents=True, exist_ok=True)
    scope_payload = {
        "portal_id": str(campaign["portal_id"]),
        "campaign_id": str(campaign["campaign_id"]),
        "video_id": str(video_id),
        "keywords": keywords,
        "target_public_count": int(target_count),
    }
    scope_key = hashlib.sha256(
        json.dumps(scope_payload, ensure_ascii=False, sort_keys=True,
                   separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:24]
    checkpoint_dir = cache_dir / ("scope_" + scope_key)
    checkpoint_dir.mkdir(parents=True, exist_ok=True)

    checkpoint, checkpoint_status = load_cache_safe(checkpoint_dir, 1, video_id)
    if checkpoint is None and checkpoint_status != "checkpoint_missing":
        raise RuntimeError("Could not safely inspect Stage B checkpoint: " + checkpoint_status)
    if checkpoint is not None and checkpoint.get("_quarantined"):
        raise RuntimeError(
            "Scraper checkpoint was corrupt and quarantined; refusing to restart "
            "without manual review: " + str(checkpoint.get("_quarantine_path"))
        )
    checkpoint_path = checkpoint_dir / f"tiktok_{video_id}.json"
    if checkpoint and checkpoint.get("is_complete"):
        checkpoint_path.unlink(missing_ok=True)
        checkpoint = None

    run_deadline = time.monotonic() + 3600
    quarantine_path = (
        Path(checkpoint.get("resume_state", {}).get("quarantine_file"))
        if checkpoint and isinstance(checkpoint.get("resume_state"), dict)
        and checkpoint.get("resume_state", {}).get("quarantine_file")
        else quarantine_dir / ("malformed_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + ".jsonl")
    )
    state = checkpoint.get("resume_state", {}) if checkpoint else {}
    if checkpoint and not isinstance(state, dict):
        raise RuntimeError("Scraper checkpoint resume state is invalid; refusing to restart")
    if checkpoint and state.get("scope_key") != scope_key:
        raise RuntimeError("Scraper checkpoint campaign/keyword scope mismatch")
    top_level_matches = list(checkpoint.get("comments", [])) if checkpoint else []
    page_summaries = list(state.get("page_summaries", []))
    reply_parent_jobs = list(state.get("reply_parent_jobs", []))
    reply_parent_missing_id = list(state.get("reply_parent_missing_id", []))
    reply_results = list(state.get("reply_results", []))
    quarantined_reply_sequences = set(state.get("quarantined_reply_sequences", []))
    malformed_quarantined = int(state.get("malformed_quarantined", 0))
    event_sequence = int(state.get("event_sequence", 0))
    started_at = state.get("started_at_utc") or now_utc()
    saved_paginator_state = state.get("paginator_state")
    top_level_complete = bool(state.get("top_level_complete", False))

    transport = HTTPTransport(
        connect_timeout=config.HTTP_CONNECT_TIMEOUT_SECONDS,
        read_timeout=config.HTTP_READ_TIMEOUT_SECONDS,
        overall_timeout=config.HTTP_TOTAL_TIMEOUT_SECONDS,
        proxy_url=config.get_proxy_url() or None,
        proxy_required=config.PROXY_REQUIRED,
        max_response_bytes=config.HTTP_MAX_RESPONSE_BYTES,
        max_retries=config.HTTP_MAX_RETRIES,
    )
    recovery_budget = RecoveryBudget(
        video_id=str(video_id), run_id=run_id, worker_id=1,
        maximum_retries=12, maximum_elapsed_seconds=3600,
        maximum_consecutive_failures=6,
        maximum_token_refresh_retries=6, maximum_proxy_retries=2,
    )
    token_manager = TokenManager(
        worker_id=1, transport=transport, retry_budget=recovery_budget,
    )
    adapter = TikTokAdapter(
        transport=transport, video_id=str(video_id), run_id=run_id,
        retry_budget=recovery_budget,
    )
    comment_limit = raw_collection_comment_limit(target_count)
    paginator = CommentPaginator(
        video_id=str(video_id), run_id=run_id, worker_id=1,
        transport=transport, adapter=adapter, retry_budget=recovery_budget,
        max_batches=500, max_comments=comment_limit,
        max_consecutive_empty=12, stalled_timeout_seconds=600,
        elapsed_timeout_seconds=900,
    )

    def save_checkpoint(paginator_state=None, top_complete=None):
        nonlocal saved_paginator_state, top_level_complete
        if paginator_state is not None:
            saved_paginator_state = paginator_state
        if top_complete is not None:
            top_level_complete = bool(top_complete)
        cursor = int((saved_paginator_state or {}).get("cursor", 0))
        batch_number = int((saved_paginator_state or {}).get("batch_number", 0))
        checkpoint_state = {
            "video_id": str(video_id),
            "cursor": cursor,
            "scope_key": scope_key,
            "paginator_state": saved_paginator_state,
            "top_level_complete": top_level_complete,
            "page_summaries": page_summaries,
            "reply_parent_jobs": reply_parent_jobs,
            "reply_parent_missing_id": reply_parent_missing_id,
            "reply_results": reply_results,
            "quarantined_reply_sequences": sorted(quarantined_reply_sequences),
            "malformed_quarantined": malformed_quarantined,
            "event_sequence": event_sequence,
            "started_at_utc": started_at,
            "quarantine_file": str(quarantine_path),
        }
        seen_ids = {
            str(item.get("comment_id"))
            for item in top_level_matches if item.get("comment_id")
        }
        path, error = save_and_load_cache_safe(
            checkpoint_dir, 1, str(video_id), top_level_matches, seen_ids,
            batch_number, cursor, is_final=False, run_id=run_id,
            resume_state=checkpoint_state,
        )
        if error:
            raise RuntimeError("Could not persist Stage B checkpoint: " + error)
        return path

    def quarantine_top_level(record, reason):
        nonlocal malformed_quarantined
        append_quarantine_record(
            quarantine_path, video_id=video_id, source_type="top_level",
            record=record, reason=reason,
        )
        malformed_quarantined += 1

    def inspect_top_level(source_record):
        nonlocal event_sequence
        event_sequence += 1
        sequence = event_sequence
        page_number = paginator.metadata.batch_number + 1
        raw_text = source_record.get("text")
        comment_text = raw_text if isinstance(raw_text, str) else str(raw_text or "")
        normalized = adapter.normalize_comment(str(video_id), source_record)
        found = matching_keywords(comment_text, keywords)
        comment_id = normalized.get("comment_id")
        if found and (
            not comment_id or str(comment_id) not in ignored_ids
        ):
            top_level_matches.append({
                "event_sequence": sequence,
                "page_number": page_number,
                "source_type": "top_level",
                "reply_page_number": 0,
                "record_index": 0,
                "matched_keywords": found,
                "comment_id": comment_id,
                "parent_comment_id": None,
                "text": comment_text,
                "normalized": normalized,
                "raw_record": safe_source_payload(source_record),
            })

        reply_count = normalized.get("reply_count")
        if isinstance(reply_count, int) and reply_count > 0:
            if len(reply_parent_jobs) >= 10_000:
                raise PaginationStop("max_reply_parent_jobs_reached")
            if comment_id:
                reply_parent_jobs.append({
                    "event_sequence": sequence,
                    "parent_comment_id": str(comment_id),
                    "parent_page_number": page_number,
                    "expected_reply_count": reply_count,
                })
            else:
                reply_parent_missing_id.append({
                    "event_sequence": sequence,
                    "page_number": page_number,
                    "reply_count": reply_count,
                })
        return True

    if not top_level_complete:
        initial_cursor = int(saved_paginator_state["cursor"]) if saved_paginator_state else 0

        def checkpoint_page(batch_info):
            page_number = batch_info["batch_number"]
            page_summaries.append({
                "page_number": page_number,
                "requested_cursor": batch_info["requested_cursor"],
                "next_cursor": batch_info["next_cursor"],
                "records_received": batch_info["records_received"],
                "keyword_matches_retained": sum(
                    1 for item in top_level_matches
                    if item["page_number"] == page_number
                ),
            })
            if batch_info.get("page_truncated"):
                return
            save_checkpoint(
                paginator_state=batch_info["resume_state"],
            )

        result = paginator.run(
            initial_cursor=initial_cursor,
            mstoken=token_manager.get_token,
            on_comment=inspect_top_level,
            on_batch=checkpoint_page,
            on_malformed_comment=quarantine_top_level,
            resume_state=saved_paginator_state,
        )
        if result.outcome == PaginatorOutcome.COMPLETE:
            save_checkpoint(
                paginator_state={
                    **(saved_paginator_state or {}),
                    "video_id": str(video_id),
                    "cursor": int(result.metadata.returned_cursor),
                    "cursor_history": list(paginator.cursor_checker.seen_cursors),
                    "batch_number": int(result.metadata.batch_number),
                    "records_received": int(result.metadata.records_received),
                    "records_returned": int(result.metadata.records_returned),
                    "valid_comments_extracted": int(result.metadata.valid_comments_extracted),
                    "duplicate_comments": int(result.metadata.duplicate_comments),
                    "missing_comment_ids": int(result.metadata.missing_comment_ids),
                    "malformed_rejected": int(result.metadata.malformed_rejected),
                    "consecutive_empty_batches": 0,
                    "pages_without_new_comments": 0,
                    "reported_total_high_water": (saved_paginator_state or {}).get("reported_total_high_water"),
                },
                top_complete=True,
            )
    else:
        # A completed top-level phase is resumed directly into reply collection.
        from pagination_state import PaginationMetadata
        result = None

    if top_level_complete:
        completed_sequences = {
            item.get("event_sequence") for item in reply_results
            if item.get("outcome") == "COMPLETE"
        }
        pending_jobs = [
            item for item in reply_parent_jobs
            if item["event_sequence"] not in completed_sequences
        ]
        def collect_one(job):
            malformed = []
            def quarantine_reply(record, reason):
                append_quarantine_record(
                    quarantine_path, video_id=video_id, source_type="reply",
                    record=record, reason=reason,
                )
                malformed.append((record, reason))
            reply = collect_reply_pages(
                adapter=adapter,
                token_provider=token_manager.get_token,
                parent_comment_id=job["parent_comment_id"],
                deadline_check=lambda: time.monotonic() < run_deadline,
                on_malformed=quarantine_reply,
            )
            matches = []
            if reply["outcome"] == "COMPLETE":
                for record_index, source_record in enumerate(reply["records"]):
                    text_value = source_record.get("text")
                    comment_text = text_value if isinstance(text_value, str) else str(text_value or "")
                    found = matching_keywords(comment_text, keywords)
                    if not found:
                        continue
                    normalized = adapter.normalize_comment(str(video_id), source_record)
                    normalized["parent_comment_id"] = str(job["parent_comment_id"])
                    normalized["is_reply"] = True
                    comment_id = normalized.get("comment_id")
                    if comment_id and str(comment_id) in ignored_ids:
                        continue
                    matches.append({
                        "event_sequence": job["event_sequence"],
                        "page_number": job["parent_page_number"],
                        "source_type": "reply",
                        "reply_page_number": 0,
                        "record_index": record_index,
                        "matched_keywords": found,
                        "comment_id": comment_id,
                        "parent_comment_id": str(job["parent_comment_id"]),
                        "text": comment_text,
                        "normalized": normalized,
                        "raw_record": safe_source_payload(source_record),
                    })
            return {
                "parent_comment_id": job["parent_comment_id"],
                "event_sequence": job["event_sequence"],
                "pages_requested": reply["pages_requested"],
                "records_received": reply["records_received"],
                "malformed_records": reply["malformed_records"],
                "missing_comment_ids": reply["missing_comment_ids"],
                "outcome": reply["outcome"],
                "error": reply["error"],
                "matches": matches,
                "quarantine_count": len(malformed),
            }

        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="stage-b-reply") as pool:
            futures = {}
            jobs_iter = iter(pending_jobs)
            exhausted = False
            while futures or not exhausted:
                while not exhausted and len(futures) < 2 and time.monotonic() < run_deadline:
                    try:
                        job = next(jobs_iter)
                    except StopIteration:
                        exhausted = True
                        break
                    futures[pool.submit(collect_one, job)] = job
                if not futures:
                    break
                done, _ = wait(tuple(futures), timeout=max(0, run_deadline-time.monotonic()),
                               return_when=FIRST_COMPLETED)
                if not done:
                    break
                for future in done:
                    job = futures.pop(future)
                    try:
                        reply_result = future.result()
                    except Exception as error:
                        reply_result = {
                            "parent_comment_id": job["parent_comment_id"],
                            "event_sequence": job["event_sequence"],
                            "pages_requested": 0, "records_received": 0,
                            "malformed_records": 0, "missing_comment_ids": 0,
                            "outcome": "FAILED", "error": f"{type(error).__name__}: {error}",
                            "matches": [], "quarantine_count": 0,
                        }
                    reply_results[:] = [
                        item for item in reply_results
                        if item.get("event_sequence") != reply_result.get("event_sequence")
                    ]
                    reply_results.append(reply_result)
                    save_checkpoint()

    reply_matches = [
        match for reply in reply_results for match in reply.get("matches", [])
    ]
    reply_errors = [
        {"event_sequence": item.get("event_sequence"),
         "parent_comment_id": item.get("parent_comment_id"),
         "error": item.get("error")}
        for item in reply_results if item.get("outcome") != "COMPLETE"
    ]
    completed_sequences = {
        item.get("event_sequence") for item in reply_results
        if item.get("outcome") == "COMPLETE"
    }
    for job in reply_parent_jobs:
        if job["event_sequence"] not in completed_sequences and not any(
            item.get("event_sequence") == job["event_sequence"] for item in reply_errors
        ):
            reply_errors.append({
                "event_sequence": job["event_sequence"],
                "parent_comment_id": job["parent_comment_id"],
                "error": "reply_job_not_completed_within_run_budget",
            })
    for item in reply_parent_missing_id:
        reply_errors.append({
            "event_sequence": item["event_sequence"],
            "parent_comment_id": None,
            "error": "parent_reports_replies_without_comment_id",
        })

    top_outcome = result.outcome if result is not None else PaginatorOutcome.COMPLETE
    top_malformed = int(result.metadata.malformed_rejected) if result is not None else int(
        (saved_paginator_state or {}).get("malformed_rejected", 0)
    )
    reply_malformed = sum(int(item.get("malformed_records", 0)) for item in reply_results)
    malformed_quarantined_total = malformed_quarantined + sum(
        int(item.get("quarantine_count", 0)) for item in reply_results
    )
    malformed_rejected = top_malformed + reply_malformed
    malformed_complete = malformed_rejected == 0 and malformed_quarantined_total == malformed_rejected
    collection_complete = (
        top_outcome == PaginatorOutcome.COMPLETE
        and not reply_errors
        and malformed_complete
    )
    all_matches = top_level_matches + reply_matches
    all_matches.sort(key=lambda item: (
        item["event_sequence"],
        0 if item["source_type"] == "top_level" else 1,
        item["reply_page_number"],
        item["record_index"],
    ))
    comments = [_stage_c_comment(item, video_id) for item in all_matches]
    total_received = (
        int(result.metadata.records_received) if result is not None
        else int((saved_paginator_state or {}).get("records_received", 0))
    ) + sum(int(item.get("records_received", 0)) for item in reply_results)
    summary = {
        "collection_complete": collection_complete,
        "pagination_outcome": top_outcome.name,
        "top_level_records_received": (
            int(result.metadata.records_received) if result is not None
            else int((saved_paginator_state or {}).get("records_received", 0))
        ),
        "top_level_matches": len(top_level_matches),
        "reply_parent_jobs": len(reply_parent_jobs),
        "reply_records_received": sum(int(item.get("records_received", 0)) for item in reply_results),
        "reply_matches": len(reply_matches),
        "reply_errors": reply_errors,
        "malformed_records_rejected": malformed_rejected,
        "malformed_records_quarantined": malformed_quarantined_total,
        "missing_reply_parent_ids": len(reply_parent_missing_id),
        "comments_received_total": total_received,
        "ignored_ids_loaded": len(ignored_ids),
        "checkpoint": str(checkpoint_path),
        "quarantine_file": str(quarantine_path) if malformed_quarantined else None,
        "recovery_budget": recovery_budget.snapshot(),
    }
    return comments, summary


def run(args) -> int:
    standalone_locks = []
    if not args.dry_run and os.environ.get("PIPELINE_LOCK_HELD") != "1":
        try:
            standalone_locks = acquire_standalone_locks()
        except Exception as error:
            print(f"ERROR: {error}")
            return 2

    db_path = Path(args.db).expanduser().resolve()
    if db_path != DEFAULT_DB.resolve() and not args.dry_run and not args.data_dir:
        print("ERROR: --data-dir is required with a non-default/test database to isolate Stage B files.")
        return 2
    global CONTENT_DIR
    if args.content_dir:
        CONTENT_DIR = Path(args.content_dir).expanduser().resolve()
    elif db_path != DEFAULT_DB.resolve():
        CONTENT_DIR = Path(args.data_dir).expanduser().resolve() / "Content"
    if not db_path.is_file():
        print(f"ERROR: SQLite database not found: {db_path}")
        return 2

    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    try:
        require_schema(conn)
        if not args.dry_run:
            conn.execute(
                """
                UPDATE campaigns_sync
                   SET scrape_status = 'pending',
                       scrape_error = 'Recovered after an interrupted Stage B run'
                 WHERE scrape_status = 'processing'
                   AND removed_at IS NULL AND deleted_at IS NULL
                   AND lower(trim(COALESCE(status, ''))) = 'active'
                """
            )
            conn.commit()
        if args.force_campaign_id:
            forced = conn.execute(
                """SELECT 1 FROM campaigns_sync
                     WHERE campaign_id = ? AND removed_at IS NULL AND deleted_at IS NULL
                       AND lower(trim(COALESCE(status, ''))) = 'active'""",
                (args.force_campaign_id,),
            ).fetchone()
            if forced is None:
                raise RuntimeError(f"Forced campaign is missing or inactive: {args.force_campaign_id}")
        queue = load_queue(conn, args.limit, args.force_campaign_id)
        print(f"Stage B queue: {len(queue)} campaign(s); dry_run={args.dry_run}")
        for index, campaign in enumerate(queue, 1):
            try:
                video_id, _author = parse_video_target(campaign["url"])
                keywords = parse_keywords(campaign["keywords"])
                if not keywords:
                    raise ValueError("Campaign has no valid configured keywords")
                output_path = campaign_output_path(campaign)
                if not args.dry_run and not output_path.exists():
                    raise FileNotFoundError(f"Stage A campaign placeholder is missing: {output_path}")
                print(
                    f"[{index}/{len(queue)}] campaign={campaign['campaign_id']} "
                    f"portal={campaign['portal_id']} name={campaign['name']!r} "
                    f"video_id={video_id} public_count={campaign['total_comments_count']} "
                    f"status={campaign['scrape_status']} output={output_path}"
                )
            except Exception as error:
                print(f"[{index}/{len(queue)}] INVALID CAMPAIGN {campaign['campaign_id']}: {error}")
                if not args.dry_run:
                    update_campaign(conn, campaign["campaign_id"], "failed",
                                    f"CAMPAIGN_VALIDATION_ERROR: {str(error)[:850]}")
        if args.dry_run:
            print("DRY RUN: no scraper calls or SQLite status changes were made.")
            return 0
        if not queue:
            print("Stage B: no pending or failed campaigns.")
            return 0

        failures = 0
        stage_c_failures = 0
        for index, campaign in enumerate(queue, 1):
            try:
                video_id, author = parse_video_target(campaign["url"])
                keywords = parse_keywords(campaign["keywords"])
                target_count = int(campaign["total_comments_count"] or 0)
                ignored_ids = load_processed_comment_ids(
                    conn, campaign["portal_id"], campaign["campaign_id"], video_id, keywords
                )
                scope_payload = json.dumps({
                    "portal_id": str(campaign["portal_id"]),
                    "campaign_id": str(campaign["campaign_id"]),
                    "video_id": video_id,
                    "keywords": keywords,
                }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                scope_key = hashlib.sha256(scope_payload.encode("utf-8")).hexdigest()[:24]
                campaign_cache_dir = (
                    Path(args.data_dir).expanduser().resolve() / "cache"
                    if args.data_dir else STAGE_B_DIR / "cache_filter_ignorelist"
                )
                campaign_cache_dir.mkdir(parents=True, exist_ok=True)
                update_campaign(conn, campaign["campaign_id"], "processing")
                run_id = "campaign_" + uuid.uuid4().hex
                print(
                    f"Stage B Filter + Ignore List [{index}/{len(queue)}]: "
                    f"{campaign['name']!r}, video={video_id}, keywords={keywords!r}, "
                    f"public_count={target_count}, ignored_ids={len(ignored_ids)}"
                )
                comments, summary = collect_campaign_with_filter_ignorelist(
                    campaign, video_id, author, keywords, ignored_ids,
                    target_count, campaign_cache_dir, run_id,
                )
                if not summary["collection_complete"]:
                    raise RuntimeError(
                        "Collection incomplete; checkpoint retained and Ignore List unchanged: "
                        + json.dumps(summary, ensure_ascii=False, default=str)[:700]
                    )

                output_file, actual_comment_count = persist_campaign_json(
                    {"comments": comments}, campaign, video_id, target_count
                )
                current = conn.execute(
                    "SELECT total_comments_count FROM campaigns_sync WHERE campaign_id = ?",
                    (campaign["campaign_id"],),
                ).fetchone()
                current_count = int(current["total_comments_count"]) if current else None
                if current_count == target_count:
                    final_status, error_message = "completed", None
                else:
                    final_status, error_message = "pending", "Public count changed while Stage B was scraping"
                update_campaign(
                    conn, campaign["campaign_id"], final_status, error_message,
                    last_scraped_count=target_count,
                    scraped_comment_count=summary["comments_received_total"],
                    output_file=output_file,
                )
                # Stage C owns Ignore List advancement after successful lead ingestion.
                if final_status == "completed":
                    checkpoint_path = Path(summary["checkpoint"])
                    checkpoint_path.unlink(missing_ok=True)
                print(
                    f"Stage B result: campaign={campaign['campaign_id']} "
                    f"status={final_status} raw_records={summary['comments_received_total']} "
                    f"new_matching_comments={actual_comment_count} "
                    f"top_level_matches={summary['top_level_matches']} "
                    f"reply_matches={summary['reply_matches']} "
                    f"ignored_ids_loaded={summary['ignored_ids_loaded']} "
                    f"reply_errors={len(summary['reply_errors'])} "
                    f"malformed_rejected={summary['malformed_records_rejected']} "
                    f"output={output_file}"
                )

                if args.stage_c_after_each and final_status == "completed":
                    stage_c_command = [
                        sys.executable, str(ROOT / "stage_cd_ingest" / "stage_c.py"),
                        "--campaign-id", str(campaign["campaign_id"]),
                    ]
                    stage_c_env = os.environ.copy()
                    stage_c_env["PIPELINE_LOCK_HELD"] = "1"
                    try:
                        stage_c_result = subprocess.run(
                            stage_c_command, cwd=str(ROOT), env=stage_c_env, check=False,
                        )
                        if stage_c_result.returncode:
                            stage_c_failures += 1
                            print(f"Stage C FAILED: campaign={campaign['campaign_id']} exit_code={stage_c_result.returncode}")
                    except OSError as stage_c_error:
                        stage_c_failures += 1
                        print(
                            f"Stage C could not start: campaign={campaign['campaign_id']} "
                            f"error={type(stage_c_error).__name__}: {stage_c_error}"
                        )
            except Exception as error:
                failures += 1
                message = f"{type(error).__name__}: {str(error)[:850]}"
                update_campaign(conn, campaign["campaign_id"], "failed", message)
                print(f"Stage B FAILED: campaign={campaign['campaign_id']} error={message}")

        print(
            f"Stage B finished: campaigns={len(queue)} failures={failures}; "
            f"Stage C per-campaign failures={stage_c_failures}"
        )
        return 0 if failures == 0 and stage_c_failures == 0 else 2
    finally:
        conn.close()
        for handle in reversed(standalone_locks):
            handle.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Process Stage A campaign count changes through Stage B.")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="SQLite database path")
    parser.add_argument("--limit", type=int, default=0, help="process/inspect only the first N queued campaigns")
    parser.add_argument(
        "--force-campaign-id",
        help="process only this active campaign, regardless of scrape_status; excludes all other campaigns",
    )
    parser.add_argument("--data-dir", help="isolated Stage B cache/results/diagnostics root (required with --db test copies)")
    parser.add_argument("--content-dir", help="campaign JSON root; test databases default to <data-dir>/Content")
    parser.add_argument(
        "--stage-c-after-each",
        action="store_true",
        help="run Stage C for each campaign immediately after its Stage B JSON is verified",
    )
    parser.add_argument("--dry-run", action="store_true", help="list eligible campaigns without scraping or DB writes")
    args = parser.parse_args()
    if args.limit < 0:
        parser.error("--limit cannot be negative")
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
