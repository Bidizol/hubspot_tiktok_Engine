#!/usr/bin/env python3
"""Run production Stage C logic against the isolated TEST SQLite database.

This adapter converts the TEST Stage B matched-only output into the canonical
JSON shape expected by stage_cd_ingest/stage_c.py. Stage C remains SQLite-only;
Supabase synchronization and HubSpot deal creation are never invoked here.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
STAGE_C_SCRIPT = ROOT / "stage_cd_ingest" / "stage_c.py"
VIDEO_PATH = re.compile(r"(?:^|/)@([^/]+)/video/([0-9]+)(?:/|$)")


def safe_component(value: object, label: str) -> str:
    text = str(value if value is not None else "")
    if not text or text in {".", ".."} or any(char in text for char in ("/", "\\", "\x00")):
        raise ValueError(f"Unsafe {label}: {text!r}")
    return text


def parse_video_id(url: str) -> str:
    parsed = urlparse(url)
    match = VIDEO_PATH.search(parsed.path)
    if parsed.scheme != "https" or parsed.hostname != "www.tiktok.com" or not match:
        raise ValueError("Unsupported campaign URL; expected https://www.tiktok.com/@author/video/ID")
    return match.group(2)


def latest_stage_b_output(data_dir: Path, campaign_id: str) -> Path:
    output_dir = data_dir / "test_output" / campaign_id
    if output_dir.is_symlink() or not output_dir.is_dir():
        raise FileNotFoundError(f"TEST Stage B output directory not found or unsafe: {output_dir}")
    files = [path for path in output_dir.glob("*.json") if path.is_file() and not path.is_symlink()]
    if not files:
        raise FileNotFoundError(f"No Stage B JSON output found for campaign {campaign_id}: {output_dir}")
    return max(files, key=lambda path: (path.stat().st_mtime_ns, path.name))


def build_canonical_payload(source_path: Path, campaign: sqlite3.Row) -> dict:
    try:
        source = json.loads(source_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read Stage B JSON {source_path}: {exc}") from exc

    if not isinstance(source, dict) or not isinstance(source.get("comments"), list):
        raise ValueError("Stage B JSON must contain a comments array")

    expected_video_id = parse_video_id(str(campaign["url"]))
    source_video_id = str(source.get("video_id") or "").strip()
    if source_video_id != expected_video_id:
        raise ValueError(
            f"Stage B video_id mismatch: {source_video_id!r} != {expected_video_id!r}"
        )

    canonical_comments = []
    for index, item in enumerate(source["comments"]):
        if not isinstance(item, dict):
            raise ValueError(f"Stage B comment at index {index} is not an object")
        normalized = item.get("normalized")
        if not isinstance(normalized, dict):
            raise ValueError(f"Stage B comment at index {index} has no normalized object")

        text = normalized.get("text", item.get("text"))
        video_id = str(normalized.get("video_id") or source_video_id)
        if video_id != expected_video_id:
            raise ValueError(
                f"Stage B comment at index {index} has mismatched video_id {video_id!r}"
            )
        if not isinstance(text, str) or not text.strip():
            continue

        canonical_comments.append({
            "comment_id": normalized.get("comment_id") or item.get("comment_id"),
            "user_id": normalized.get("user_id"),
            "username": normalized.get("username"),
            "text": text,
            "video_id": video_id,
        })

    return {
        "run": {
            "source": "stage_b_filter_TEST",
            "total_comments": len(canonical_comments),
            "pagination_outcome": source.get("pagination_outcome"),
        },
        "_campaign": {
            "campaign_id": str(campaign["campaign_id"]),
            "portal_id": str(campaign["portal_id"]),
            "name": str(campaign["name"]),
            "video_id": expected_video_id,
            "public_count_at_scrape": campaign["last_scraped_public_count"],
        },
        "comments": canonical_comments,
    }


def write_canonical_file(
    payload: dict, campaign: sqlite3.Row, content_dir: Path
) -> Path:
    portal_id = safe_component(campaign["portal_id"], "portal_id")
    name = safe_component(campaign["name"], "campaign name")
    root = content_dir.resolve()
    if content_dir.is_symlink() or (content_dir.exists() and not content_dir.is_dir()):
        raise RuntimeError(f"Stage C TEST content root is not a safe directory: {content_dir}")

    portal_dir = content_dir / portal_id
    if portal_dir.is_symlink() or (portal_dir.exists() and not portal_dir.is_dir()):
        raise RuntimeError(f"Stage C TEST portal directory is not a safe directory: {portal_dir}")
    portal_dir.mkdir(parents=True, exist_ok=True)

    output_path = portal_dir / f"{name}.json"
    if output_path.is_symlink():
        raise RuntimeError(f"Refusing to write through symlink: {output_path}")
    if not output_path.resolve().is_relative_to(root):
        raise RuntimeError(f"Stage C TEST output resolves outside content directory: {output_path}")

    temporary_path = output_path.with_suffix(".json.tmp")
    temporary_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(output_path)
    return output_path.resolve()


def acquire_lock(data_dir: Path):
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / "stage_c_test.lock"
    handle = lock_path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise RuntimeError(f"Another TEST Stage C runner holds the lock: {lock_path}")
    return handle


def run(args) -> int:
    db_path = args.db.expanduser().resolve()
    data_dir = args.data_dir.expanduser().resolve()
    content_dir = data_dir / "stage_c_content"

    if not db_path.is_file():
        raise FileNotFoundError(f"TEST SQLite database not found: {db_path}")
    if not STAGE_C_SCRIPT.is_file():
        raise FileNotFoundError(f"Production Stage C reference script not found: {STAGE_C_SCRIPT}")

    lock = acquire_lock(data_dir)
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    failures = 0
    dry_run_db = None
    try:
        required = {
            row["name"] for row in conn.execute("PRAGMA table_info(campaigns_sync)")
        }
        needed = {
            "campaign_id", "portal_id", "name", "url", "status", "deleted_at",
            "removed_at", "scrape_status", "scrape_output_file", "stage_c_status",
            "last_scraped_public_count",
        }
        missing = sorted(needed - required)
        if missing:
            raise RuntimeError("TEST campaigns_sync missing columns: " + ", ".join(missing))

        lead_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='comment_leads'"
        ).fetchone()
        if lead_table is None:
            raise RuntimeError("TEST comment_leads table is missing; Stage C migration is required")

        queue = list(conn.execute(
            """
            SELECT campaign_id, portal_id, name, url, status, deleted_at,
                   removed_at, scrape_status, scrape_output_file,
                   stage_c_status, last_scraped_public_count
              FROM campaigns_sync
             WHERE lower(trim(COALESCE(status, ''))) = 'active'
               AND deleted_at IS NULL
               AND removed_at IS NULL
               AND lower(trim(COALESCE(scrape_status, ''))) = 'completed'
               AND COALESCE(stage_c_status, 'pending') IN ('pending', 'failed')
             ORDER BY portal_id, name, campaign_id
            """
        ))
        if args.campaign_id:
            queue = [row for row in queue if str(row["campaign_id"]) == args.campaign_id]

        stage_c_db_path = db_path
        if args.dry_run and queue:
            temporary = tempfile.NamedTemporaryFile(
                prefix="stage_c_test_dry_run_", suffix=".db",
                dir=str(data_dir), delete=False,
            )
            temporary.close()
            dry_run_db = Path(temporary.name)
            source_conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
            target_conn = sqlite3.connect(str(dry_run_db), timeout=30)
            try:
                source_conn.backup(target_conn)
            finally:
                target_conn.close()
                source_conn.close()
            stage_c_db_path = dry_run_db

        print(f"TEST Stage C queue: {len(queue)} campaign(s); dry_run={args.dry_run}")
        for index, campaign in enumerate(queue, 1):
            campaign_id = str(campaign["campaign_id"])
            try:
                source_path = latest_stage_b_output(data_dir, campaign_id)
                payload = build_canonical_payload(source_path, campaign)
                canonical_path = write_canonical_file(payload, campaign, content_dir)

                target_db = stage_c_db_path if args.dry_run else db_path
                target_conn = sqlite3.connect(str(target_db), timeout=30)
                try:
                    target_conn.execute(
                        "UPDATE campaigns_sync SET scrape_output_file = ? WHERE campaign_id = ?",
                        (str(canonical_path), campaign_id),
                    )
                    target_conn.commit()
                finally:
                    target_conn.close()

                print(
                    f"[{index}/{len(queue)}] campaign={campaign_id} "
                    f"source_comments={len(payload['comments'])} "
                    f"canonical_file={canonical_path}"
                )

                command = [
                    sys.executable, str(STAGE_C_SCRIPT),
                    "--db", str(stage_c_db_path),
                    "--content-dir", str(content_dir),
                    "--campaign-id", campaign_id,
                ]
                if args.dry_run:
                    command.append("--dry-run")

                completed = subprocess.run(
                    command, cwd=str(ROOT), env=os.environ.copy(), check=False
                )
                if completed.returncode != 0:
                    raise RuntimeError(
                        f"production Stage C script exited with status {completed.returncode}"
                    )
                if args.dry_run:
                    canonical_path.unlink(missing_ok=True)
            except Exception as exc:
                failures += 1
                message = f"{type(exc).__name__}: {str(exc)[:800]}"
                if not args.dry_run:
                    conn.execute(
                        "UPDATE campaigns_sync SET stage_c_status = 'failed', stage_c_error = ? "
                        "WHERE campaign_id = ?",
                        (message, campaign_id),
                    )
                    conn.commit()
                print(
                    f"TEST Stage C FAILED campaign={campaign_id}: {message}",
                    file=sys.stderr,
                )

        if failures:
            print(f"TEST Stage C finished: campaigns={len(queue)} failures={failures}")
            return 2
        print("TEST Stage C completed." if queue else "TEST Stage C: no eligible campaigns.")
        return 0
    finally:
        conn.close()
        lock.close()
        if dry_run_db is not None:
            dry_run_db.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run production Stage C processing against an isolated TEST SQLite database."
    )
    parser.add_argument("--db", type=Path, required=True, help="isolated TEST SQLite database")
    parser.add_argument("--data-dir", type=Path, required=True, help="isolated TEST Stage B output directory")
    parser.add_argument("--campaign-id", help="process one campaign only")
    parser.add_argument("--dry-run", action="store_true", help="validate and preview without SQLite writes")
    args = parser.parse_args()
    return run(args)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("Interrupted by user.", file=sys.stderr)
        raise SystemExit(130)
