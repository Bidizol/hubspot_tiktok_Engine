#!/usr/bin/env python3
"""Run Stage B sequentially for campaigns queued by Stage A in SQLite.

This adapter owns campaign-level Stage B state. The existing TikTok scraper
remains the collection engine and is invoked for one campaign/video at a time.
"""

from __future__ import annotations

import argparse
import fcntl
import importlib.util
import os
import re
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse


ROOT = Path(__file__).resolve().parents[1]
STAGE_B_DIR = ROOT / "stage_b_scraper"
DEFAULT_DB = ROOT / "stage_a_comment_count" / "tiktok_metrics.db"
ENGINE_FILE = STAGE_B_DIR / "tiktokscraper-1.py"
VIDEO_PATH = re.compile(r"(?:^|/)@([^/]+)/video/([0-9]+)(?:/|$)")


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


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


def load_engine(data_dir: str | None = None):
    # Force one scraper worker on the Raspberry Pi; campaigns are also
    # submitted one at a time by this adapter.
    os.environ['MAX_WORKERS'] = '1'
    if data_dir:
        data_root = Path(data_dir).expanduser().resolve()
        os.environ['CACHE_DIR'] = str(data_root / 'cache')
        os.environ['OUTPUT_DIR'] = str(data_root / 'results')
        os.environ['ERROR_REPORT_DIR'] = str(data_root / 'error_reports')
        os.environ['DATABASE_PATH'] = str(data_root / 'scraper.sqlite3')
    if not ENGINE_FILE.is_file():
        raise FileNotFoundError(f"Stage B scraper entry point missing: {ENGINE_FILE}")
    sys.path.insert(0, str(STAGE_B_DIR))
    sys.path.insert(0, str(ROOT))
    spec = importlib.util.spec_from_file_location("stage_b_tiktok_engine", ENGINE_FILE)
    if spec is None or spec.loader is None:
        raise RuntimeError("Could not load the existing Stage B scraper module")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def require_schema(conn: sqlite3.Connection) -> None:
    existing = {row[1] for row in conn.execute("PRAGMA table_info(campaigns_sync)")}
    required = {
        "campaign_id", "portal_id", "name", "url", "status", "deleted_at",
        "removed_at", "total_comments_count", "scrape_status",
        "last_scraped_public_count", "scrape_error",
    }
    missing = sorted(required - existing)
    if missing:
        raise RuntimeError("campaigns_sync is missing required columns: " + ", ".join(missing))


def load_queue(conn: sqlite3.Connection, limit: int = 0, campaign_name: str | None = None):
    sql = """
        SELECT campaign_id, portal_id, name, url, total_comments_count, scrape_status
          FROM campaigns_sync
         WHERE removed_at IS NULL
           AND deleted_at IS NULL
           AND lower(COALESCE(status, '')) = 'active'
           AND scrape_status IN ('pending', 'failed')
    """
    if campaign_name:
        sql += " AND name = ?"
        rows = list(conn.execute(sql + " ORDER BY portal_id, url, campaign_id", (campaign_name,)))
    else:
        rows = list(conn.execute(sql + " ORDER BY portal_id, url, campaign_id"))
    return rows[:limit] if limit > 0 else rows


def update_campaign(conn, campaign_id, status, error=None, last_scraped_count=None):
    conn.execute(
        """
        UPDATE campaigns_sync
           SET scrape_status = ?,
               scrape_error = ?,
               last_scraped_public_count =
                   CASE WHEN ? IS NULL THEN last_scraped_public_count ELSE ? END
         WHERE campaign_id = ?
        """,
        (status, error, last_scraped_count, last_scraped_count, campaign_id),
    )
    conn.commit()


def acquire_standalone_locks():
    """Prevent a manual Stage B run from overlapping the pipeline or Stage A cron."""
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
        print('ERROR: --data-dir is required with a non-default/test database to isolate Stage B files.')
        return 2
    if not db_path.is_file():
        print(f"ERROR: SQLite database not found: {db_path}")
        return 2

    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")

    try:
        require_schema(conn)

        # A previous process may have been interrupted after setting processing.
        # The global pipeline lock guarantees no other pipeline is active here.
        if not args.dry_run:
            conn.execute(
                """
                UPDATE campaigns_sync
                   SET scrape_status = 'pending',
                       scrape_error = 'Recovered after an interrupted Stage B run'
                 WHERE scrape_status = 'processing'
                """
            )
            conn.commit()

        queue = load_queue(conn, args.limit, args.campaign_name)
        print(f"Stage B queue: {len(queue)} campaign(s); dry_run={args.dry_run}")

        for index, campaign in enumerate(queue, 1):
            try:
                video_id, author = parse_video_target(campaign["url"])
            except Exception as error:
                print(
                    f"[{index}/{len(queue)}] INVALID URL "
                    f"campaign={campaign['campaign_id']} name={campaign['name']!r}: {error}"
                )
                if not args.dry_run:
                    update_campaign(
                        conn, campaign["campaign_id"], "failed",
                        f"URL_PARSE_ERROR: {str(error)[:900]}",
                    )
                continue

            print(
                f"[{index}/{len(queue)}] campaign={campaign['campaign_id']} "
                f"portal={campaign['portal_id']} name={campaign['name']!r} "
                f"video_id={video_id} public_count={campaign['total_comments_count']} "
                f"status={campaign['scrape_status']}"
            )

        if args.dry_run:
            print("DRY RUN: no scraper calls or SQLite status changes were made.")
            return 0

        if not queue:
            print("Stage B: no pending or failed campaigns.")
            return 0

        engine = load_engine(args.data_dir)
        failures = 0

        # Process exactly one campaign at a time. No campaign-level parallelism.
        for index, campaign in enumerate(queue, 1):
            try:
                video_id, author = parse_video_target(campaign["url"])
            except Exception:
                failures += 1
                continue

            target_count = int(campaign["total_comments_count"])
            update_campaign(conn, campaign["campaign_id"], "processing")

            run_id = "campaign_" + uuid.uuid4().hex
            print(
                f"Stage B scraping [{index}/{len(queue)}]: "
                f"{campaign['name']!r}, video={video_id}, target_count={target_count}"
            )

            try:
                result = engine.scrape_videos_and_export(
                    [(video_id, author)],
                    max_workers=1,
                    run_id=run_id,
                )
                video_results = result.get("results") or []
                if len(video_results) != 1:
                    raise RuntimeError("Scraper returned an unexpected number of video results")

                video_result = video_results[0]
                if video_result.get("status") != "completed" or result.get("interrupted"):
                    detail = (
                        video_result.get("stop_reason")
                        or video_result.get("error_code")
                        or video_result.get("status")
                        or "unknown scraper outcome"
                    )
                    raise RuntimeError(f"Scrape did not complete: {detail}")

                current = conn.execute(
                    "SELECT total_comments_count FROM campaigns_sync WHERE campaign_id = ?",
                    (campaign["campaign_id"],),
                ).fetchone()
                current_count = int(current["total_comments_count"]) if current else None

                if current_count == target_count:
                    update_campaign(
                        conn, campaign["campaign_id"], "completed",
                        last_scraped_count=target_count,
                    )
                else:
                    # A newer Stage A count arrived during scraping. Do not mark it
                    # as scraped; leave the campaign queued for another pass.
                    update_campaign(
                        conn, campaign["campaign_id"], "pending",
                        "Public count changed while Stage B was scraping",
                        last_scraped_count=target_count,
                    )

                outputs = result.get("outputs") or {}
                print(
                    f"Stage B result: campaign={campaign['campaign_id']} "
                    f"status={video_result.get('status')} "
                    f"comments={video_result.get('total_comments', 0)} "
                    f"summary={outputs.get('summary_path')}"
                )

            except Exception as error:
                failures += 1
                message = f"{type(error).__name__}: {str(error)[:850]}"
                update_campaign(conn, campaign["campaign_id"], "failed", message)
                print(
                    f"Stage B FAILED: campaign={campaign['campaign_id']} "
                    f"error={message}"
                )

        print(f"Stage B finished: campaigns={len(queue)} failures={failures}")
        return 0 if failures == 0 else 2

    finally:
        conn.close()
        for handle in reversed(standalone_locks):
            handle.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Process Stage A campaign count changes through Stage B.")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="SQLite database path")
    parser.add_argument("--limit", type=int, default=0, help="process/inspect only the first N queued campaigns")
    parser.add_argument("--campaign-name", help="restrict processing to this exact campaign name")
    parser.add_argument("--data-dir", help="isolated Stage B cache/results/diagnostics root (required with --db test copies)")
    parser.add_argument("--dry-run", action="store_true", help="list eligible campaigns without scraping or DB writes")
    args = parser.parse_args()
    if args.limit < 0:
        parser.error("--limit cannot be negative")
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
