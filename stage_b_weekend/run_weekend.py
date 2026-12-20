#!/usr/bin/env python3
"""Temporary Stage B-only weekend coverage test.

Reads the existing active-campaign snapshot from SQLite in read-only mode.
Runs a fresh, uncached full scrape for each active campaign, records only
aggregate metrics, emails each run summary, and removes raw scrape artifacts.
"""
from __future__ import annotations

import argparse
import fcntl
import gc
import json
import logging
import math
import os
import random
import re
import shutil
import smtplib
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from statistics import mean, median
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
DB_FILE = ROOT / "stage_a_comment_count" / "tiktok_metrics.db"
CONFIG_FILE = Path("/home/pi/.config/hubspot_tiktok/email.env")
WEEKEND_DIR = ROOT / "stage_b_weekend"
REPORT_DIR = WEEKEND_DIR / "reports"
METRICS_FILE = REPORT_DIR / "campaign_runs.jsonl"
LOCK_FILE = WEEKEND_DIR / "weekend.lock"
PIPELINE_LOCK = ROOT / "pipeline.lock"
STAGE_A_LOCK = ROOT / "stage_a_comment_count" / "run_stage_a.lock"
SAST = ZoneInfo("Africa/Johannesburg")
DEFAULT_STOP_AT = "2026-12-14T10:00:00+02:00"
MAX_COMMENTS_HARD_LIMIT = 25_000  # Existing paginator: 500 batches x 50 comments/page
DEFAULT_MINIMUM_COMMENT_LIMIT = 10_000
JITTER_MAX_SECONDS = 120
TEST_VIDEO_ID = "7687260350688857377"

PAGE_RE = re.compile(
    r"Pagination page received: video_id=(?P<video_id>\S+) "
    r"batch=(?P<batch>\d+) requested_cursor=(?P<requested>\S+) "
    r"api_returned_cursor=(?P<api_cursor>\S+) next_cursor=(?P<next_cursor>\S+) "
    r"has_more=(?P<has_more>\S+) records=(?P<records>\d+) "
    r"accepted=(?P<accepted>\d+) duplicates=(?P<duplicates>\d+) "
    r"consecutive_no_new=(?P<consecutive_no_new>\d+) "
    r"reported_total=(?P<reported_total>\S+) "
    r"continue_after_page=(?P<continue_after_page>\S+)"
)


def local_now() -> datetime:
    return datetime.now(SAST)


def parse_aware_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("stop-at must include a timezone offset")
    return parsed.astimezone(SAST)


def safe_int(value, default=0):
    try:
        if value is None or isinstance(value, bool):
            return default
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def calculate_coverage(raw_records_retained: int, public_count):
    if public_count is None:
        return None, None
    public = safe_int(public_count, -1)
    if public <= 0:
        return None, None
    retained = max(0, safe_int(raw_records_retained, 0))
    return round((retained / public) * 100.0, 2), public - retained


def parse_page_event(message: str):
    match = PAGE_RE.search(message)
    if not match:
        return None
    data = match.groupdict()
    for key in ("batch", "requested", "api_cursor", "next_cursor", "records",
                "accepted", "duplicates", "consecutive_no_new", "reported_total"):
        if key in data:
            if data[key] in ("None", "null", ""):
                data[key] = None
            else:
                try:
                    data[key] = int(data[key])
                except (TypeError, ValueError):
                    data[key] = None
    for key in ("has_more", "continue_after_page"):
        data[key] = str(data[key]).lower() == "true"
    return data


def analyse_pagination(events: list[dict], pagination_metrics: dict) -> dict:
    if not events:
        return {
            "pages": safe_int(pagination_metrics.get("batch_number"), 0),
            "page_records_received": safe_int(pagination_metrics.get("records_received"), 0),
            "page_comments_accepted": safe_int(pagination_metrics.get("valid_comments_extracted"), 0),
            "page_duplicates": safe_int(pagination_metrics.get("duplicate_comments"), 0),
            "empty_pages": safe_int(pagination_metrics.get("consecutive_empty_batches"), 0),
            "pages_without_new_comments": safe_int(pagination_metrics.get("pages_without_new_comments"), 0),
            "cursor_consistent": None,
            "cursor_chain_errors": None,
            "cursor_regressions": None,
            "cursor_stalls": None,
            "terminal_confirmation_pages": None,
            "api_reported_total_first_page": None,
            "api_reported_total_last_page": None,
            "api_reported_total_min": None,
            "api_reported_total_max": None,
            "terminal_requested_cursor": None,
            "terminal_api_cursor": None,
            "terminal_has_more": None,
            "terminal_page_records": None,
            "terminal_continue_after_page": None,
            "telemetry_available": False,
        }

    chain_errors = 0
    regressions = 0
    cursor_stalls = 0
    terminal_confirmations = 0
    for index, event in enumerate(events):
        requested = event.get("requested")
        next_cursor = event.get("next_cursor")
        api_cursor = event.get("api_cursor")
        if requested is None or next_cursor is None:
            chain_errors += 1
        else:
            # TikTok may return an API cursor on a terminal page even though
            # the paginator intentionally keeps its internal cursor unchanged.
            # Only compare the API cursor when the scraper will follow it.
            if event.get("continue_after_page") and api_cursor is not None and api_cursor != next_cursor:
                chain_errors += 1
            if next_cursor < requested:
                regressions += 1
            if next_cursor == requested:
                if event.get("continue_after_page"):
                    cursor_stalls += 1
                else:
                    terminal_confirmations += 1
        if index:
            previous_next = events[index - 1].get("next_cursor")
            if requested is None or previous_next is None or requested != previous_next:
                chain_errors += 1

    cursor_consistent = chain_errors == 0 and regressions == 0 and cursor_stalls == 0

    reported_totals = [
        event["reported_total"]
        for event in events
        if isinstance(event.get("reported_total"), int)
        and not isinstance(event.get("reported_total"), bool)
    ]

    terminal_event = events[-1]

    return {
        "pages": len(events),
        "page_records_received": sum(safe_int(e.get("records"), 0) for e in events),
        "page_comments_accepted": sum(safe_int(e.get("accepted"), 0) for e in events),
        "page_duplicates": sum(safe_int(e.get("duplicates"), 0) for e in events),
        "empty_pages": sum(1 for e in events if safe_int(e.get("records"), 0) == 0),
        "pages_without_new_comments": sum(
            1 for e in events if safe_int(e.get("records"), 0) > 0
            and safe_int(e.get("accepted"), 0) == 0
        ),
        "cursor_consistent": cursor_consistent,
        "cursor_chain_errors": chain_errors,
        "cursor_regressions": regressions,
        "cursor_stalls": cursor_stalls,
        "terminal_confirmation_pages": terminal_confirmations,
        "api_reported_total_first_page": reported_totals[0] if reported_totals else None,
        "api_reported_total_last_page": reported_totals[-1] if reported_totals else None,
        "api_reported_total_min": min(reported_totals) if reported_totals else None,
        "api_reported_total_max": max(reported_totals) if reported_totals else None,
        "terminal_requested_cursor": terminal_event.get("requested"),
        "terminal_api_cursor": terminal_event.get("api_cursor"),
        "terminal_has_more": terminal_event.get("has_more"),
        "terminal_page_records": terminal_event.get("records"),
        "terminal_continue_after_page": terminal_event.get("continue_after_page"),
        "telemetry_available": True,
    }


class PageCapture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.INFO)
        self.events = []

    def emit(self, record):
        try:
            event = parse_page_event(record.getMessage())
            if event is not None:
                self.events.append(event)
        except Exception:
            self.handleError(record)


def open_read_only_database(path: Path):
    if not path.is_file():
        raise FileNotFoundError(f"Campaign database not found: {path}")
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def load_active_campaigns(conn):
    from stage_b_scraper.run_stage_b_from_sqlite import require_schema

    require_schema(conn)
    rows = conn.execute(
        """
        SELECT
            cs.campaign_id,
            cs.portal_id,
            cs.name,
            cs.url,
            cs.total_comments_count AS public_count,
            (
                SELECT m.ts
                  FROM metrics_v2 AS m
                 WHERE m.campaign_id = cs.campaign_id
                   AND m.status = 'ok'
                   AND m.comment_count IS NOT NULL
                 ORDER BY m.id DESC
                 LIMIT 1
            ) AS public_count_observed_at
        FROM campaigns_sync AS cs
        WHERE cs.removed_at IS NULL
          AND cs.deleted_at IS NULL
          AND lower(trim(COALESCE(cs.status, ''))) = 'active'
          AND instr(cs.url, '/video/' || ?) > 0
        ORDER BY cs.portal_id, cs.name, cs.campaign_id
        """,
        (TEST_VIDEO_ID,),
    ).fetchall()
    if len(rows) > 1:
        raise RuntimeError(
            f"Expected one active campaign for test video {TEST_VIDEO_ID}, found {len(rows)}; refusing to scrape."
        )
    return [dict(row) for row in rows]


def append_metric(record: dict):
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    with METRICS_FILE.open("a", encoding="utf-8") as stream:
        stream.write(encoded + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def read_metric_records():
    if not METRICS_FILE.is_file():
        return []
    records = []
    with METRICS_FILE.open("r", encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                print(f"WARNING: ignoring malformed metrics line {line_number}")
                continue
            if item.get("record_type") == "campaign":
                records.append(item)
    return records


def aggregate_rows(rows: list[dict]) -> dict:
    # Historical deduplicated observations must never be mixed with raw mode.
    rows = [r for r in rows if r.get("collection_mode") == "raw_no_dedupe"]
    measured = [r for r in rows if r.get("coverage_pct") is not None]
    total_public = sum(safe_int(r.get("public_count"), 0) for r in measured)
    total_raw = sum(safe_int(r.get("raw_records_retained"), 0) for r in measured)
    total_records = sum(safe_int(r.get("records_received"), 0) for r in rows)
    cursor_measured = [r for r in rows if r.get("cursor_consistent") is not None]
    weighted_coverage = round(total_raw / total_public * 100.0, 2) if total_public else None
    return {
        "campaign_observations": len(rows),
        "measured_observations": len(measured),
        "weighted_coverage_pct": weighted_coverage,
        "mean_campaign_coverage_pct": round(mean([r["coverage_pct"] for r in measured]), 2) if measured else None,
        "observations_at_least_90": sum(1 for r in measured if r["coverage_pct"] >= 90),
        "observations_at_least_85": sum(1 for r in measured if r["coverage_pct"] >= 85),
        "observations_below_85": sum(1 for r in measured if r["coverage_pct"] < 85),
        "total_raw_records_retained": total_raw,
        "total_public_count_reference": total_public,
        "total_deviation": total_public - total_raw,
        "total_records_received": total_records,
        "cursor_observations": len(cursor_measured),
        "cursor_consistent_observations": sum(1 for r in cursor_measured if r["cursor_consistent"]),
        "cursor_consistency_pct": round(
            sum(1 for r in cursor_measured if r["cursor_consistent"]) / len(cursor_measured) * 100.0, 2
        ) if cursor_measured else None,
        "completed_campaign_scrapes": sum(1 for r in rows if r.get("status") == "completed"),
        "incomplete_campaign_scrapes": sum(1 for r in rows if r.get("status") != "completed"),
        "cap_limited_observations": sum(1 for r in rows if r.get("limit_may_have_truncated")),
    }


def format_coverage(value):
    return "n/a" if value is None else f"{value:.2f}%"


def build_run_email(run_id: str, started_at: str, finished_at: str, rows: list[dict], run_error=None) -> tuple[str, str]:
    stats = aggregate_rows(rows)
    subject_coverage = format_coverage(stats["weighted_coverage_pct"])
    subject = (
        f"Stage B Weekend — {len(rows)} campaign scrapes, "
        f"{subject_coverage} raw-record/reference ratio"
    )
    lines = [
        "STAGE B WEEKEND SCRAPE — RUN COMPLETED",
        "",
        f"Run ID: {run_id}",
        f"Started: {started_at}",
        f"Finished: {finished_at}",
        f"Campaigns attempted: {len(rows)}",
        f"Completed: {stats['completed_campaign_scrapes']}",
        f"Incomplete/failed: {stats['incomplete_campaign_scrapes']}",
        "",
        "RAW RECORDS VS PUBLIC REFERENCE",
        f"Weighted raw-record/reference ratio: {subject_coverage}",
        f"Mean campaign-run ratio: {format_coverage(stats['mean_campaign_coverage_pct'])}",
        f"Ratio at least 90%: {stats['observations_at_least_90']}/{stats['measured_observations']}",
        f"Ratio at least 85%: {stats['observations_at_least_85']}/{stats['measured_observations']}",
        f"Ratio below 85%: {stats['observations_below_85']}/{stats['measured_observations']}",
        f"Raw comment records retained (duplicates included): {stats['total_raw_records_retained']:,}",
        f"Public-count reference total: {stats['total_public_count_reference']:,}",
        f"Sum of per-run deviations (reference minus collected): {stats['total_deviation']:+,}",
        "",
        "PAGINATION SUMMARY",
        f"Records received across pages: {stats['total_records_received']:,}",
        "Duplicate-based filtering: disabled in raw collection mode",
        f"Cursor-consistent campaigns: {stats['cursor_consistent_observations']}/{stats['cursor_observations']}",
        f"Cursor consistency rate: {format_coverage(stats['cursor_consistency_pct'])}",
        "",
        "CAMPAIGN DETAILS",
    ]
    total_campaigns = len(rows)
    for index, row in enumerate(rows, start=1):
        public = row.get("public_count")
        public_text = "unknown" if public is None else str(safe_int(public, 0))
        retained = safe_int(row.get("raw_records_retained"), 0)
        deviation = row.get("deviation")
        deviation_text = "n/a" if deviation is None else f"{safe_int(deviation):+d}"
        cursor_text = (
            "not measured" if row.get("cursor_consistent") is None
            else ("consistent" if row["cursor_consistent"] else "inconsistent")
        )
        lines.extend([
            "",
            f"{index:02d}/{total_campaigns:02d}  {row.get('name') or 'Unnamed campaign'}",
            f"Portal: {row.get('portal_id')} | Status: {row.get('status')}",
            f"Raw records retained/public reference: {retained}/{public_text} | Observed ratio: {format_coverage(row.get('coverage_pct'))} | Deviation: {deviation_text}",
            f"Pages: {safe_int(row.get('pages'))} | Missing IDs: {safe_int(row.get('missing_comment_ids'))} | Cursor: {cursor_text}",
            f"Pagination: {row.get('pagination_outcome') or 'unknown'} | Cap risk: {'YES' if row.get('limit_may_have_truncated') else 'no'} | Duration: {safe_int(row.get('duration_seconds'))} seconds",
        ])
        if row.get("stop_reason") and row.get("status") != "completed":
            lines.append(f"Stop reason: {row['stop_reason']}")
        if row.get("public_count_observed_at"):
            lines.append(f"Public-count reference observed: {row['public_count_observed_at']}")
        lines.append("-" * 56)
    if run_error:
        lines.extend(["", f"RUN ERROR: {run_error}"])
    lines.extend([
        "",
        "INTERPRETATION",
        "Observed ratio is raw records retained divided by the last public-count value stored in SQLite; duplicates are included.",
        "Stage A is paused during this test, so the public-count reference is not refreshed between runs.",
        "The ratio is an observed comparison, not proof of ground-truth completeness. Count changes during the weekend can affect the deviation.",
        "Raw comment exports and per-video caches are temporary and are deleted after metrics are recorded.",
    ])
    return subject, "\n".join(lines)


def send_email(subject: str, body: str):
    load_dotenv(str(CONFIG_FILE), override=True)
    sender = os.environ.get("SENDER_EMAIL", "").strip()
    password = os.environ.get("SENDER_PASSWORD", "")
    recipient = os.environ.get("RECIPIENT_EMAIL", "").strip()
    if not sender or not password or not recipient:
        raise RuntimeError("Weekend email settings are incomplete in the configured email file.")
    message = MIMEMultipart()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject
    message.attach(MIMEText(body, "plain", "utf-8"))
    with smtplib.SMTP("smtp.gmail.com", 587, timeout=20) as server:
        server.starttls()
        server.login(sender, password)
        server.send_message(message)


def acquire_locks(blocking: bool = False):
    handles = []
    for path in (PIPELINE_LOCK, STAGE_A_LOCK, LOCK_FILE):
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "a+")
        try:
            operation = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(handle.fileno(), operation)
        except BlockingIOError:
            handle.close()
            for held in reversed(handles):
                held.close()
            return None
        handles.append(handle)
    return handles


def cleanup_stale_temp_dirs(max_age_seconds: int = 6 * 60 * 60):
    """Remove only abandoned weekend temp roots after exclusive pipeline locks are held."""
    now = time.time()
    for path in Path("/tmp").glob("stage_b_weekend_*"):
        try:
            if path.is_dir() and now - path.stat().st_mtime > max_age_seconds:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            continue


def remove_campaign_temp_artifacts(engine, output_dir: str | None, video_id: str):
    if output_dir:
        shutil.rmtree(output_dir, ignore_errors=True)
    cache_file = Path(engine.CACHE_DIR) / f"tiktok_{video_id}.json"
    cache_file.unlink(missing_ok=True)
    quarantine_file = Path(engine.CACHE_DIR) / "quarantine" / f"worker_1_{video_id}.jsonl"
    quarantine_file.unlink(missing_ok=True)


def scrape_campaign(engine, campaign: dict, temp_root: Path, run_id: str) -> dict:
    from stage_b_scraper.run_stage_b_from_sqlite import parse_video_target

    started = time.monotonic()
    public_count = campaign.get("public_count")
    public_count = None if public_count is None else safe_int(public_count, 0)
    base = {
        "campaign_id": str(campaign.get("campaign_id") or ""),
        "portal_id": str(campaign.get("portal_id") or ""),
        "name": str(campaign.get("name") or "(unnamed)"),
        "url": str(campaign.get("url") or ""),
        "public_count": public_count,
        "public_count_observed_at": campaign.get("public_count_observed_at"),
        "run_id": run_id,
    }
    try:
        video_id, author = parse_video_target(base["url"])
    except Exception as error:
        return {
            **base, "status": "failed", "collection_mode": "raw_no_dedupe",
            "raw_records_retained": 0, "records_received": 0,
            "duplicates_skipped": 0, "pages": 0, "coverage_pct": None, "deviation": None,
            "pagination_outcome": "NOT_STARTED", "stop_reason": f"invalid_campaign_url:{type(error).__name__}",
            "cursor_consistent": None, "duration_seconds": round(time.monotonic() - started, 3),
        }

    target = max(0, safe_int(public_count, 0))
    comment_limit = min(MAX_COMMENTS_HARD_LIMIT, max(DEFAULT_MINIMUM_COMMENT_LIMIT, math.ceil(target * 1.15)))
    engine.MAX_COMMENTS = comment_limit

    page_capture = PageCapture()
    paginator_logger = logging.getLogger("comment_paginator")
    previous_level = paginator_logger.level
    paginator_logger.setLevel(logging.INFO)
    paginator_logger.addHandler(page_capture)
    result = None
    output_dir = None
    try:
        __import__("os").environ["STAGE_B_WEEKEND_COLLECT_REPLIES"] = "1"
        try:
            result = engine.scrape_videos_and_export(
                [(video_id, author)],
            max_workers=1,
            run_id=f"weekend_{run_id}_{uuid.uuid4().hex[:8]}",
                raw_collection=True,
            )
        finally:
            __import__("os").environ.pop(
                "STAGE_B_WEEKEND_COLLECT_REPLIES", None
            )
        outputs = result.get("outputs") or {}
        output_dir = outputs.get("output_dir")
        video_results = result.get("results") or []
        if len(video_results) != 1:
            raise RuntimeError("scraper returned an unexpected number of video results")
        video_result = video_results[0]
        pagination_metrics = video_result.get("pagination_metrics") or {}
        pagination = analyse_pagination(page_capture.events, pagination_metrics)
        raw_records_retained = safe_int(video_result.get("total_comments"), 0)
        coverage, deviation = calculate_coverage(raw_records_retained, public_count)
        records_received = safe_int(video_result.get("records_received"), pagination["page_records_received"])
        status = str(video_result.get("status") or "unknown")
        if result.get("interrupted") and status == "completed":
            status = "partial"
        row = {
            **base,
            "video_id": video_id,
            "status": status,
            "collection_mode": "raw_no_dedupe",
            "raw_records_retained": raw_records_retained,
            "records_received": records_received,
            "duplicates_skipped": safe_int(
                video_result.get("duplicate_reply_ids_skipped"), 0
            ),
            "top_level_records_retained": safe_int(
                video_result.get("top_level_records_retained"), 0
            ),
            "reply_records_retained": safe_int(
                video_result.get("reply_records_retained"), 0
            ),
            "reply_pages": safe_int(video_result.get("reply_pages"), 0),
            "reply_parent_errors": safe_int(
                video_result.get("reply_parent_errors"), 0
            ),
            "pages": pagination["pages"],
            "coverage_pct": coverage,
            "deviation": deviation,
            "pagination_outcome": video_result.get("pagination_outcome"),
            "stop_reason": video_result.get("stop_reason") or result.get("stop_reason"),
            "missing_comment_ids": safe_int(video_result.get("invalid_missing_ids"), 0),
            "malformed_records": safe_int(pagination_metrics.get("malformed_rejected"), 0),
            "pages_without_new_comments": pagination["pages_without_new_comments"],
            "empty_pages": pagination["empty_pages"],
            "cursor_consistent": pagination["cursor_consistent"],
            "cursor_chain_errors": pagination["cursor_chain_errors"],
            "cursor_regressions": pagination["cursor_regressions"],
            "cursor_stalls": pagination["cursor_stalls"],
            "terminal_confirmation_pages": pagination["terminal_confirmation_pages"],
            "api_reported_total_first_page": pagination["api_reported_total_first_page"],
            "api_reported_total_last_page": pagination["api_reported_total_last_page"],
            "api_reported_total_min": pagination["api_reported_total_min"],
            "api_reported_total_max": pagination["api_reported_total_max"],
            "terminal_requested_cursor": pagination["terminal_requested_cursor"],
            "terminal_api_cursor": pagination["terminal_api_cursor"],
            "terminal_has_more": pagination["terminal_has_more"],
            "terminal_page_records": pagination["terminal_page_records"],
            "terminal_continue_after_page": pagination["terminal_continue_after_page"],
            "pagination_telemetry_available": pagination["telemetry_available"],
            "comment_limit": comment_limit,
            "limit_may_have_truncated": bool(
                target > comment_limit
                or video_result.get("stop_reason") in {"max_comments_reached", "max_batches_reached"}
            ),
            "duration_seconds": round(time.monotonic() - started, 3),
            "error_code": video_result.get("error_code"),
            "error_type": video_result.get("error_type"),
            "cache_errors": video_result.get("cache_errors") or [],
        }
        return row
    except Exception as error:
        coverage, deviation = calculate_coverage(0, public_count)
        return {
            **base, "video_id": video_id, "status": "failed", "collection_mode": "raw_no_dedupe",
            "raw_records_retained": 0, "records_received": 0, "duplicates_skipped": 0,
            "pages": len(page_capture.events),
            "coverage_pct": coverage, "deviation": deviation, "pagination_outcome": "FAILED",
            "stop_reason": f"{type(error).__name__}:{str(error)[:250]}",
            "cursor_consistent": None, "duration_seconds": round(time.monotonic() - started, 3),
        }
    finally:
        paginator_logger.removeHandler(page_capture)
        paginator_logger.setLevel(previous_level)
        remove_campaign_temp_artifacts(engine, output_dir, video_id)
        result = None
        gc.collect()


def run_once(stop_at: datetime, no_jitter: bool = False, dry_run: bool = False) -> int:
    handles = acquire_locks()
    if handles is None:
        print("STAGE B WEEKEND SKIPPED: another pipeline, Stage A, or weekend scrape owns a lock.")
        return 0

    cleanup_stale_temp_dirs()
    temp_root = None
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + uuid.uuid4().hex[:8]
    started_at = local_now().isoformat()
    rows = []
    run_error = None
    try:
        if local_now() >= stop_at:
            print(f"Weekend scrape window closed at {stop_at.isoformat()}; no scrape started.")
            return 0
        if not no_jitter and not dry_run:
            delay = random.randint(0, JITTER_MAX_SECONDS)
            print(f"Randomized start delay: {delay} seconds")
            time.sleep(delay)
            if local_now() >= stop_at:
                print("Weekend scrape window closed during jitter; no scrape started.")
                return 0

        conn = open_read_only_database(DB_FILE)
        try:
            campaigns = load_active_campaigns(conn)
        finally:
            conn.close()

        print(f"Stage B Weekend: {len(campaigns)} active campaign(s); run_id={run_id}")
        if dry_run:
            for campaign in campaigns:
                print(
                    f"DRY RUN portal={campaign.get('portal_id')} "
                    f"name={campaign.get('name')!r} public_count={campaign.get('public_count')}"
                )
            return 0

        if not campaigns:
            run_error = "No active campaigns were found in the local SQLite snapshot."
        else:
            temp_root = Path(tempfile.mkdtemp(prefix=f"stage_b_weekend_{run_id}_", dir="/tmp"))
            os.chmod(temp_root, 0o700)
            os.environ["MAX_WORKERS"] = "1"
            os.environ["MAX_RUN_COMMENTS"] = "100000"
            os.environ["MAX_COMMENTS"] = str(DEFAULT_MINIMUM_COMMENT_LIMIT)
            from stage_b_scraper.run_stage_b_from_sqlite import load_engine
            engine = load_engine(str(temp_root))

            for index, campaign in enumerate(campaigns, 1):
                print(
                    f"[{index}/{len(campaigns)}] Full scrape: "
                    f"portal={campaign.get('portal_id')} name={campaign.get('name')!r}"
                )
                row = scrape_campaign(engine, campaign, temp_root, run_id)
                rows.append(row)
                append_metric({
                    "record_type": "campaign",
                    "recorded_at": local_now().isoformat(),
                    **row,
                })
                print(
                    f"  result={row.get('status')} raw_records_retained={row.get('raw_records_retained')} "
                    f"public_reference={row.get('public_count')} "
                    f"raw_record_ratio={format_coverage(row.get('coverage_pct'))} "
                    f"pages={row.get('pages')} missing_ids={row.get('missing_comment_ids')} "
                    f"cursor_consistent={row.get('cursor_consistent')}"
                )
                if local_now() >= stop_at:
                    run_error = "The 10:00 SAST weekend cutoff was reached during this run."
                    break

        finished_at = local_now().isoformat()
        append_metric({
            "record_type": "run",
            "run_id": run_id,
            "started_at": started_at,
            "finished_at": finished_at,
            "campaigns_attempted": len(rows),
            "run_error": run_error,
        })
        subject, body = build_run_email(run_id, started_at, finished_at, rows, run_error)
        try:
            send_email(subject, body)
            print(f"Completion email sent for run {run_id}.")
        except Exception as error:
            print(f"EMAIL FAILED: {type(error).__name__}; metrics have been retained.")
            return 2
        return 0 if not run_error and all(r.get("status") == "completed" for r in rows) else 2
    except Exception as error:
        run_error = f"{type(error).__name__}: {str(error)[:300]}"
        print(f"STAGE B WEEKEND RUN ERROR: {run_error}")
        finished_at = local_now().isoformat()
        try:
            append_metric({
                "record_type": "run",
                "run_id": run_id,
                "started_at": started_at,
                "finished_at": finished_at,
                "campaigns_attempted": len(rows),
                "run_error": run_error,
            })
        except Exception as metrics_error:
            print(f"METRICS WRITE FAILED: {type(metrics_error).__name__}")
        if rows:
            subject, body = build_run_email(run_id, started_at, finished_at, rows, run_error)
            try:
                send_email(subject, body)
                print(f"Partial-run email sent for run {run_id}.")
            except Exception as email_error:
                print(f"EMAIL FAILED: {type(email_error).__name__}; metrics have been retained.")
        return 2
    finally:
        if temp_root is not None:
            shutil.rmtree(temp_root, ignore_errors=True)
        for handle in reversed(handles):
            handle.close()


def build_final_report() -> tuple[str, str]:
    all_rows = read_metric_records()
    historical_rows = [r for r in all_rows if r.get("collection_mode") != "raw_no_dedupe"]
    rows = [r for r in all_rows if r.get("collection_mode") == "raw_no_dedupe"]
    stats = aggregate_rows(rows)
    by_campaign = defaultdict(list)
    by_portal = defaultdict(list)
    run_ids = set()
    for row in rows:
        by_campaign[str(row.get("campaign_id") or row.get("name"))].append(row)
        by_portal[str(row.get("portal_id") or "unknown")].append(row)
        if row.get("run_id"):
            run_ids.add(row["run_id"])

    subject = (
        f"Stage B Weekend FINAL — {len(run_ids)} runs, "
        f"{format_coverage(stats['weighted_coverage_pct'])} raw-record/reference ratio"
    )
    lines = [
        "STAGE B WEEKEND — FINAL RAW COLLECTION REPORT",
        "",
        "Test window: Friday 11 December 2026 through Monday 14 December 2026, 10:00 SAST.",
        f"Report generated: {local_now().isoformat()}",
        f"Run IDs represented in campaign observations: {len(run_ids)}",
        f"Raw-mode campaign observations: {len(rows)}",
        f"Historical deduplicated observations excluded from raw totals: {len(historical_rows)}",
        f"Distinct campaigns observed in raw mode: {len(by_campaign)}",
        "",
        "OVERALL RAW-RECORD RATIO",
        f"Weighted raw-record/reference ratio: {format_coverage(stats['weighted_coverage_pct'])}",
        f"Mean campaign-run ratio: {format_coverage(stats['mean_campaign_coverage_pct'])}",
        f"Observations with ratio at least 90%: {stats['observations_at_least_90']}/{stats['measured_observations']}",
        f"Observations with ratio at least 85%: {stats['observations_at_least_85']}/{stats['measured_observations']}",
        f"Observations with ratio below 85%: {stats['observations_below_85']}/{stats['measured_observations']}",
        f"Raw comment records retained (duplicates included): {stats['total_raw_records_retained']:,}",
        f"Public-count reference sum across observations: {stats['total_public_count_reference']:,}",
        f"Net deviation (reference minus collected): {stats['total_deviation']:+,}",
        "",
        "PAGINATION AND COLLECTION",
        f"Records received from API pages: {stats['total_records_received']:,}",
        "Duplicate-based filtering: disabled; repeated records are retained",
        f"Cursor consistency: {stats['cursor_consistent_observations']}/{stats['cursor_observations']} "
        f"({format_coverage(stats['cursor_consistency_pct'])})",
        f"Completed campaign scrapes: {stats['completed_campaign_scrapes']}",
        f"Incomplete/failed campaign scrapes: {stats['incomplete_campaign_scrapes']}",
        f"Potential comment/page-cap-limited observations: {stats['cap_limited_observations']}",
        "",
        "PER-CAMPAIGN RAW-RECORD RATIOS",
        "Portal | Campaign | Runs | Mean ratio | Min | Max | Mean deviation | Completed | Cursor consistent",
    ]
    campaign_summaries = []
    for campaign_key, observations in by_campaign.items():
        measured = [r["coverage_pct"] for r in observations if r.get("coverage_pct") is not None]
        coverage_mean = round(mean(measured), 2) if measured else None
        coverage_min = round(min(measured), 2) if measured else None
        coverage_max = round(max(measured), 2) if measured else None
        first = observations[0]
        deviations = [r["deviation"] for r in observations if r.get("deviation") is not None]
        deviation_mean = round(mean(deviations), 1) if deviations else None
        cursor_rows = [r for r in observations if r.get("cursor_consistent") is not None]
        cursor_ok = sum(1 for r in cursor_rows if r.get("cursor_consistent"))
        campaign_summaries.append((coverage_mean, first, len(observations), coverage_min, coverage_max,
                                   deviation_mean,
                                   sum(1 for r in observations if r.get("status") == "completed"),
                                   cursor_ok, len(cursor_rows)))
    campaign_summaries.sort(key=lambda item: (
        item[0] is None, item[0] if item[0] is not None else -1
    ))
    for avg, first, count, low, high, deviation_avg, completed, cursor_ok, cursor_total in campaign_summaries:
        deviation_text = "n/a" if deviation_avg is None else f"{deviation_avg:+.1f}"
        lines.append(
            f"{first.get('portal_id')} | {first.get('name')} | {count} | "
            f"{format_coverage(avg)} | {format_coverage(low)} | {format_coverage(high)} | "
            f"{deviation_text} | {completed}/{count} | {cursor_ok}/{cursor_total}"
        )

    lines.extend(["", "PER-PORTAL RAW-RECORD RATIOS", "Portal | Observations | Mean ratio | At least 90% | Below 85%"])
    for portal, observations in sorted(by_portal.items()):
        measured = [r["coverage_pct"] for r in observations if r.get("coverage_pct") is not None]
        lines.append(
            f"{portal} | {len(observations)} | "
            f"{format_coverage(round(mean(measured), 2) if measured else None)} | "
            f"{sum(1 for value in measured if value >= 90)} | "
            f"{sum(1 for value in measured if value < 85)}"
        )

    lines.extend([
        "",
        "DEVIATION AND ACCURACY NOTES",
        "Each raw-mode observation compares raw records retained, including duplicates, with the most recently stored public comment count.",
        "Historical deduplicated-mode observations are excluded from raw-mode totals and campaign comparisons.",
        "Stage A was paused, so public-count references were not refreshed during this test window.",
        "Repeated observations are not independent ground-truth samples; comments and public counts can change between runs.",
        "Ratios above 100% are possible when comments arrive after the reference count was captured or the reference is stale.",
        "The report measures scraper retrieval against the stored reference, not the absolute number of comments visible to every TikTok user.",
        "",
        "RAW DATA RETENTION",
        "Raw comment exports and per-video caches were temporary and deleted after each campaign scrape.",
        "Only compact campaign/run metrics were retained in stage_b_weekend/reports/campaign_runs.jsonl.",
    ])
    return subject, "\n".join(lines)


def send_final_report() -> int:
    handles = acquire_locks(blocking=True)
    if handles is None:
        print("FINAL REPORT BLOCKED: could not acquire pipeline locks.")
        return 2
    try:
        subject, body = build_final_report()
        try:
            send_email(subject, body)
        except Exception as error:
            print(f"FINAL REPORT EMAIL FAILED: {type(error).__name__}")
            return 2
        print(f"Final weekend report emailed. Metrics file: {METRICS_FILE}")
        return 0
    finally:
        for handle in reversed(handles):
            handle.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage B Weekend full-scrape coverage test.")
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--once", action="store_true", help="run one full scrape cycle over every active campaign")
    modes.add_argument("--dry-run", action="store_true", help="list active campaigns without scraping or emailing")
    modes.add_argument("--final-report", action="store_true", help="email the accumulated Monday report")
    parser.add_argument("--stop-at", default=DEFAULT_STOP_AT, help="timezone-aware cutoff, default Monday 10:00 SAST")
    parser.add_argument("--no-jitter", action="store_true", help="skip randomized delay; intended for controlled manual tests")
    args = parser.parse_args()

    try:
        stop_at = parse_aware_datetime(args.stop_at)
    except ValueError as error:
        parser.error(str(error))

    if args.final_report:
        return send_final_report()
    return run_once(stop_at, no_jitter=args.no_jitter, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
