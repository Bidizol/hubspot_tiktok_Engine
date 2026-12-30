#!/usr/bin/env python3
"""Run the TEST keyword/reply collector from an isolated SQLite campaign copy.

The source database is copied once with SQLite's backup API. All queue-state
writes are made only to the TEST copy; the production database is never opened
for writing by this runner.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlparse
import re


ROOT = Path(__file__).resolve().parents[1]
COLLECTOR = Path(__file__).resolve().parent / "run_mercedes_keyword_test.py"
STAGE_C_RUNNER = Path(__file__).resolve().parent / "run_stage_c_test_from_sqlite.py"
VIDEO_PATH = re.compile(r"(?:^|/)@([^/]+)/video/([0-9]+)(?:/|$)")



def initialize_test_database(source_path: Path, test_path: Path) -> None:
    """Create a one-time, consistent SQLite backup without modifying the source."""
    source_path = source_path.expanduser().resolve()
    test_path = test_path.expanduser().resolve()
    if not source_path.is_file():
        raise FileNotFoundError(f"Source SQLite database not found: {source_path}")
    if test_path.exists():
        raise FileExistsError(
            f"Refusing to overwrite existing TEST database: {test_path}"
        )

    test_path.parent.mkdir(parents=True, exist_ok=True)
    source_uri = f"file:{source_path}?mode=ro"
    source = sqlite3.connect(source_uri, uri=True, timeout=30)
    destination = sqlite3.connect(str(test_path), timeout=30)
    try:
        source.backup(destination)
        integrity = destination.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"Copied TEST database failed integrity check: {integrity}")
    except Exception:
        destination.close()
        source.close()
        test_path.unlink(missing_ok=True)
        raise
    else:
        destination.close()
        source.close()
    print(f"Initialized isolated TEST database from read-only source: {test_path}")


def require_schema(conn: sqlite3.Connection) -> None:
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(campaigns_sync)")
    }
    required = {
        "campaign_id", "portal_id", "name", "url", "keywords", "status",
        "deleted_at", "removed_at", "scrape_status", "scrape_error",
        "stage_c_status", "stage_c_error",
    }
    missing = sorted(required - columns)
    if missing:
        raise RuntimeError(
            "TEST database is missing required campaign-state columns: "
            + ", ".join(missing)
            + ". Initialize a new TEST copy from the current production database "
              "with --initialize-from; do not migrate or overwrite the old copy."
        )


def parse_video_target(url: str) -> tuple[str, str]:
    parsed = urlparse(url)
    match = VIDEO_PATH.search(parsed.path)
    if parsed.scheme != "https" or parsed.hostname != "www.tiktok.com" or not match:
        raise ValueError("Unsupported TikTok campaign URL; expected https://www.tiktok.com/@author/video/ID")
    author = unquote(match.group(1)).strip()
    video_id = match.group(2).strip()
    if not author or not video_id.isdigit():
        raise ValueError("Campaign URL does not contain a valid author and video ID")
    return video_id, author


def load_queue(conn: sqlite3.Connection, limit: int = 0):
    rows = list(conn.execute(
        """
        SELECT campaign_id, portal_id, name, url, keywords, scrape_status
          FROM campaigns_sync
         WHERE removed_at IS NULL
           AND deleted_at IS NULL
           AND lower(trim(COALESCE(status, ''))) = 'active'
           AND lower(trim(COALESCE(scrape_status, ''))) IN ('pending', 'failed')
         ORDER BY portal_id, url, campaign_id
        """
    ))
    return rows[:limit] if limit > 0 else rows


def set_campaign_status(
    conn: sqlite3.Connection,
    campaign_id: str,
    status: str,
    error: str | None = None,
) -> None:
    conn.execute(
        """
        UPDATE campaigns_sync
           SET scrape_status = ?, scrape_error = ?,
            stage_c_status = CASE WHEN ? = 'completed' THEN 'pending' ELSE stage_c_status END,
            stage_c_error = CASE WHEN ? = 'completed' THEN NULL ELSE stage_c_error END
         WHERE campaign_id = ?
        """,
        (status, error, status, status, campaign_id),
    )
    conn.commit()


def acquire_lock(data_dir: Path):
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / "stage_b_test.lock"
    handle = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise RuntimeError(f"Another TEST runner holds the lock: {lock_path}")
    return handle


def run_stage_c(args, data_dir: Path) -> int:
    if not STAGE_C_RUNNER.is_file():
        print(f"ERROR: TEST Stage C runner not found: {STAGE_C_RUNNER}", file=sys.stderr)
        return 2
    command = [
        sys.executable, str(STAGE_C_RUNNER),
        "--db", str(args.db.expanduser().resolve()),
        "--data-dir", str(data_dir),
    ]
    print("Starting TEST Stage C using the production SQLite-only Stage C logic.")
    completed = subprocess.run(command, cwd=str(ROOT), env=os.environ.copy(), check=False)
    return completed.returncode


def run(args) -> int:
    db_path = args.db.expanduser().resolve()
    data_dir = args.data_dir.expanduser().resolve()

    if args.initialize_from:
        initialize_test_database(args.initialize_from, db_path)
    elif not db_path.is_file():
        raise FileNotFoundError(
            f"TEST database not found: {db_path}. Supply --initialize-from once."
        )

    if not COLLECTOR.is_file():
        raise FileNotFoundError(f"TEST collector not found: {COLLECTOR}")

    lock_handle = acquire_lock(data_dir)
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")

    try:
        require_schema(conn)

        if not args.dry_run:
            # Match production recovery: an interrupted active campaign is
            # returned to pending so the next TEST invocation can retry it.
            conn.execute(
                """
                UPDATE campaigns_sync
                   SET scrape_status = 'pending',
                       scrape_error = 'Recovered after an interrupted TEST Stage B run'
                 WHERE lower(trim(COALESCE(scrape_status, ''))) = 'processing'
                   AND removed_at IS NULL
                   AND deleted_at IS NULL
                   AND lower(trim(COALESCE(status, ''))) = 'active'
                """
            )
            conn.commit()

        queue = load_queue(conn, args.limit)
        print(f"TEST Stage B queue: {len(queue)} campaign(s); dry_run={args.dry_run}")
        for index, campaign in enumerate(queue, 1):
            try:
                video_id, author = parse_video_target(campaign["url"])
                keywords = [item.strip() for item in (campaign["keywords"] or "").split(",") if item.strip()]
                if not keywords:
                    raise ValueError("Campaign has no configured keywords")
                print(
                    f"[{index}/{len(queue)}] campaign={campaign['campaign_id']} "
                    f"portal={campaign['portal_id']} name={campaign['name']!r} "
                    f"video_id={video_id} keywords={keywords!r} "
                    f"queue_status={campaign['scrape_status']}"
                )
            except Exception as error:
                print(f"INVALID CAMPAIGN {campaign['campaign_id']}: {error}")
                if not args.dry_run:
                    set_campaign_status(
                        conn, campaign["campaign_id"], "failed",
                        f"CAMPAIGN_VALIDATION_ERROR: {str(error)[:850]}",
                    )

        if args.dry_run:
            print("DRY RUN: no TikTok requests or SQLite status changes were made.")
            return 0
        if not queue:
            print("TEST Stage B: no active pending/failed campaigns.")
            stage_c_code = run_stage_c(args, data_dir)
            return 0 if stage_c_code == 0 else 2

        failures = 0
        for index, campaign in enumerate(queue, 1):
            try:
                video_id, author = parse_video_target(campaign["url"])
                keywords = [item.strip() for item in (campaign["keywords"] or "").split(",") if item.strip()]
                if not keywords:
                    raise ValueError("Campaign has no configured keywords")
            except Exception as error:
                failures += 1
                set_campaign_status(
                    conn, campaign["campaign_id"], "failed",
                    f"CAMPAIGN_VALIDATION_ERROR: {str(error)[:850]}",
                )
                continue

            campaign_output = data_dir / "test_output" / str(campaign["campaign_id"])
            set_campaign_status(conn, campaign["campaign_id"], "processing")
            command = [
                sys.executable,
                str(COLLECTOR),
                "--video-url", campaign["url"],
                "--keywords", ",".join(keywords),
                "--output-dir", str(campaign_output),
            ]
            print(
                f"TEST scraping [{index}/{len(queue)}]: "
                f"{campaign['name']!r}, video={video_id}"
            )
            try:
                completed = subprocess.run(
                    command,
                    cwd=str(COLLECTOR.parent),
                    env=os.environ.copy(),
                    check=False,
                )
                if completed.returncode != 0:
                    raise RuntimeError(
                        f"TEST collector exited with status {completed.returncode}"
                    )
                set_campaign_status(conn, campaign["campaign_id"], "completed")
                print(f"TEST campaign completed: {campaign['campaign_id']}")
            except Exception as error:
                failures += 1
                message = f"{type(error).__name__}: {str(error)[:850]}"
                set_campaign_status(conn, campaign["campaign_id"], "failed", message)
                print(f"TEST campaign failed: {campaign['campaign_id']} error={message}")

        print(f"TEST Stage B finished: campaigns={len(queue)} failures={failures}")
        stage_c_code = run_stage_c(args, data_dir)
        print(f"TEST Stage C runner exit status: {stage_c_code}")
        return 0 if failures == 0 and stage_c_code == 0 else 2

    finally:
        conn.close()
        lock_handle.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run the TEST keyword/reply collector from an isolated SQLite campaign copy."
    )
    parser.add_argument("--db", type=Path, required=True,
                        help="isolated TEST SQLite database path")
    parser.add_argument("--data-dir", type=Path, required=True,
                        help="isolated TEST output and lock directory")
    parser.add_argument("--initialize-from", type=Path,
                        help="copy this source database once; refuses to overwrite --db")
    parser.add_argument("--limit", type=int, default=0,
                        help="process only the first N eligible campaigns")
    parser.add_argument("--dry-run", action="store_true",
                        help="list eligible campaigns without TikTok requests or DB writes")
    args = parser.parse_args()
    if args.limit < 0:
        parser.error("--limit cannot be negative")
    return run(args)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("Interrupted by user.", file=sys.stderr)
        raise SystemExit(130)
