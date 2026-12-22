#!/usr/bin/env python3
"""Run Stage B sequentially and persist each scrape into its Stage A campaign file."""

from __future__ import annotations

import argparse
import fcntl
import importlib.util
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
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ignore_list_store import load_processed_comment_ids
from incremental_pagination_diagnostics import evaluate_incremental_pagination_order
from keyword_matching import matching_keywords, parse_keywords

STAGE_B_DIR = ROOT / "stage_b_scraper"
DEFAULT_DB = ROOT / "stage_a_comment_count" / "tiktok_metrics.db"
CONTENT_DIR = ROOT / "Content"
ENGINE_FILE = STAGE_B_DIR / "tiktokscraper-1.py"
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



def scrape_with_raw_collection(engine, video_id: str, author: str, run_id: str,
                              public_count: int) -> tuple[dict, int]:
    """Invoke production Stage B in raw collection mode with replies enabled."""
    comment_limit = raw_collection_comment_limit(public_count)
    engine.MAX_COMMENTS = comment_limit
    previous_reply_setting = os.environ.get("STAGE_B_COLLECT_REPLIES")
    os.environ["STAGE_B_COLLECT_REPLIES"] = "1"
    try:
        result = engine.scrape_videos_and_export(
            [(video_id, author)],
            max_workers=1,
            run_id=run_id,
            raw_collection=True,
            export_outputs=False,
        )
    finally:
        if previous_reply_setting is None:
            os.environ.pop("STAGE_B_COLLECT_REPLIES", None)
        else:
            os.environ["STAGE_B_COLLECT_REPLIES"] = previous_reply_setting
    return result, comment_limit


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


def load_engine(data_dir: str | None = None):
    os.environ["MAX_WORKERS"] = "1"
    if data_dir:
        data_root = Path(data_dir).expanduser().resolve()
        os.environ["CACHE_DIR"] = str(data_root / "cache")
        os.environ["OUTPUT_DIR"] = str(data_root / "results")
        os.environ["ERROR_REPORT_DIR"] = str(data_root / "error_reports")
        os.environ["DATABASE_PATH"] = str(data_root / "scraper.sqlite3")
    else:
        # Keep resumable raw-collection checkpoints separate from legacy caches.
        os.environ["CACHE_DIR"] = str(STAGE_B_DIR / "cache_raw_collection")
    if not ENGINE_FILE.is_file():
        raise FileNotFoundError(f"Stage B scraper entry point missing: {ENGINE_FILE}")
    sys.path.insert(0, str(STAGE_B_DIR))
    sys.path.insert(0, str(ROOT))
    spec = importlib.util.spec_from_file_location("stage_b_tiktok_engine", ENGINE_FILE)
    if spec is None or spec.loader is None:
        raise RuntimeError("Could not load the existing Stage B scraper module")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.RAW_CACHE_BASE_DIR = module.CACHE_DIR
    return module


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
            stream.write("\\n")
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
        # A test database must never write into the live campaign Content tree.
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
                   AND removed_at IS NULL
                   AND deleted_at IS NULL
                   AND lower(trim(COALESCE(status, ''))) = 'active'
                """
            )
            conn.commit()

        if args.force_campaign_id:
            forced = conn.execute(
                """
                SELECT 1 FROM campaigns_sync
                 WHERE campaign_id = ?
                   AND removed_at IS NULL
                   AND deleted_at IS NULL
                   AND lower(trim(COALESCE(status, ''))) = 'active'
                """,
                (args.force_campaign_id,),
            ).fetchone()
            if forced is None:
                raise RuntimeError(
                    f"Forced campaign is missing or inactive: {args.force_campaign_id}"
                )

        queue = load_queue(conn, args.limit, args.force_campaign_id)
        print(f"Stage B queue: {len(queue)} campaign(s); dry_run={args.dry_run}")

        failures = 0
        for index, campaign in enumerate(queue, 1):
            try:
                video_id, author = parse_video_target(campaign["url"])
                if not parse_keywords(campaign["keywords"]):
                    raise ValueError("Campaign has no valid configured keywords")
                output_path = campaign_output_path(campaign)
                if not args.dry_run and not output_path.exists():
                    raise FileNotFoundError(f"Stage A campaign placeholder is missing: {output_path}")
            except Exception as error:
                print(
                    f"[{index}/{len(queue)}] INVALID CAMPAIGN "
                    f"campaign={campaign['campaign_id']} name={campaign['name']!r}: {error}"
                )
                if not args.dry_run:
                    failures += 1
                    update_campaign(conn, campaign["campaign_id"], "failed",
                                    f"CAMPAIGN_VALIDATION_ERROR: {str(error)[:850]}")
                continue

            print(
                f"[{index}/{len(queue)}] campaign={campaign['campaign_id']} "
                f"portal={campaign['portal_id']} name={campaign['name']!r} "
                f"video_id={video_id} public_count={campaign['total_comments_count']} "
                f"status={campaign['scrape_status']} output={output_path}"
            )

        if args.dry_run:
            print("DRY RUN: no scraper calls or SQLite status changes were made.")
            return 0
        if not queue:
            print("Stage B: no pending or failed campaigns.")
            return 0

        engine = load_engine(args.data_dir)
        stage_c_failures = 0

        for index, campaign in enumerate(queue, 1):
            try:
                video_id, author = parse_video_target(campaign["url"])
            except Exception:
                failures += 1
                continue

            target_count = int(campaign["total_comments_count"] or 0)
            keywords = parse_keywords(campaign["keywords"])
            ignored_ids = load_processed_comment_ids(
                conn, campaign["portal_id"], campaign["campaign_id"], video_id, keywords
            )
            scope_payload = json.dumps(
                {
                    "portal_id": str(campaign["portal_id"]),
                    "campaign_id": str(campaign["campaign_id"]),
                    "video_id": video_id,
                    "keywords": keywords,
                    "target_public_count": target_count,
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            scope_key = hashlib.sha256(scope_payload.encode("utf-8")).hexdigest()[:24]
            engine.CACHE_DIR = engine.RAW_CACHE_BASE_DIR / f"scope_{scope_key}"
            engine.CACHE_DIR.mkdir(parents=True, exist_ok=True)
            update_campaign(conn, campaign["campaign_id"], "processing")
            run_id = "campaign_" + uuid.uuid4().hex
            print(
                f"Stage B scraping [{index}/{len(queue)}]: "
                f"{campaign['name']!r}, video={video_id}, target_count={target_count}"
            )

            try:
                # Production Stage B now uses the tested weekend raw/no-dedupe
                # collection mode with the same limits and one-worker execution.
                result, comment_limit = scrape_with_raw_collection(
                    engine, video_id, author, run_id, target_count
                )
                video_results = result.get("results") or []
                if len(video_results) != 1:
                    raise RuntimeError("Scraper returned an unexpected number of video results")
                video_result = video_results[0]
                if video_result.get("collection_mode") != "raw_no_dedupe":
                    raise RuntimeError("Scraper did not activate raw_no_dedupe collection mode")
                raw_retained = int(video_result.get("raw_records_retained") or 0)
                if raw_retained != int(video_result.get("total_comments") or 0):
                    raise RuntimeError("Raw collection retention count does not match collected comment count")
                reply_errors = int(video_result.get("reply_parent_errors") or 0)
                if reply_errors:
                    raise RuntimeError(f"Reply collection had {reply_errors} parent error(s)")
                if video_result.get("reply_malformed_records"):
                    raise RuntimeError(
                        f"Reply collection quarantined {video_result['reply_malformed_records']} malformed record(s)"
                    )
                if video_result.get("reply_queue_limit_reached"):
                    raise RuntimeError("Reply-parent queue limit reached; campaign collection is incomplete")
                pagination_metrics = video_result.get("pagination_metrics") or {}
                malformed_count = int(
                    pagination_metrics.get("malformed_rejected")
                    or video_result.get("malformed_comments_count")
                    or 0
                )
                if malformed_count:
                    raise RuntimeError(
                        f"Collection quarantined/rejected {malformed_count} malformed top-level record(s)"
                    )
                if video_result.get("status") != "completed" or result.get("interrupted"):
                    detail = (
                        video_result.get("stop_reason")
                        or video_result.get("error_code")
                        or video_result.get("status")
                        or "unknown scraper outcome"
                    )
                    raise RuntimeError(f"Scrape did not complete: {detail}")

                raw_comments = video_result.get("comments") or []
                incremental_diagnostic = evaluate_incremental_pagination_order(
                    raw_comments,
                    int(video_result.get("top_level_records_retained") or 0),
                    keywords,
                    ignored_ids,
                )
                incremental_report = persist_incremental_pagination_report(
                    campaign, video_id, run_id, target_count, incremental_diagnostic
                )
                print(
                    "Incremental pagination evidence: "
                    f"observed_order={incremental_diagnostic['overall_observed_order']} "
                    f"top_level={incremental_diagnostic['top_level']['status']} "
                    f"reply_parents={incremental_diagnostic['reply_parent_groups']} "
                    f"unsafe_reply_parents={incremental_diagnostic['reply_parents_with_new_matches_after_known']} "
                    f"reply_parents_without_boundary={incremental_diagnostic['reply_parents_without_known_boundary']} "
                    f"early_stop_enabled=False report={incremental_report}"
                )
                filtered_comments, filter_stats = filter_new_matching_comments(
                    raw_comments, keywords, ignored_ids
                )
                filtered_result = dict(video_result)
                filtered_result["comments"] = filtered_comments

                outputs = result.get("outputs") or {}
                output_file, actual_comment_count = persist_campaign_json(
                    filtered_result, campaign, video_id, target_count
                )
                current = conn.execute(
                    "SELECT total_comments_count FROM campaigns_sync WHERE campaign_id = ?",
                    (campaign["campaign_id"],),
                ).fetchone()
                current_count = int(current["total_comments_count"]) if current else None

                if current_count == target_count:
                    final_status = "completed"
                    error_message = None
                else:
                    final_status = "pending"
                    error_message = "Public count changed while Stage B was scraping"

                update_campaign(
                    conn, campaign["campaign_id"], final_status, error_message,
                    last_scraped_count=target_count,
                    scraped_comment_count=raw_retained,
                    output_file=output_file,
                )
                # Remove the checkpoint only after both JSON and campaign status are durable.
                engine.clear_raw_collection_checkpoint(video_id)
                print(
                    f"Stage B result: campaign={campaign['campaign_id']} "
                    f"status={final_status} raw_records_collected={raw_retained} "
                    f"new_matching_records={actual_comment_count} "
                    f"already_processed_excluded={filter_stats['already_processed_excluded']} "
                    f"keyword_unmatched_excluded={filter_stats['keyword_unmatched_excluded']} "
                    f"matching_records_missing_id={filter_stats['matching_comments_missing_id']} "
                    f"scraper_records_missing_id={video_result.get('invalid_missing_ids', 0)} "
                    f"reply_count_mismatches={video_result.get('reply_count_mismatches', 0)} "
                    f"public_count_at_scrape={target_count} comment_limit={comment_limit} "
                    f"collection_mode=raw_no_dedupe output={output_file} "
                    f"run_summary={outputs.get('summary_path')}"
                )

                if args.stage_c_after_each and final_status == "completed":
                    stage_c_script = ROOT / "stage_cd_ingest" / "stage_c.py"
                    stage_c_env = os.environ.copy()
                    stage_c_env["PIPELINE_LOCK_HELD"] = "1"
                    stage_c_command = [
                        sys.executable,
                        str(stage_c_script),
                        "--campaign-id",
                        str(campaign["campaign_id"]),
                    ]
                    print(
                        f"Stage C starting immediately after Stage B: "
                        f"campaign={campaign['campaign_id']}"
                    )
                    try:
                        stage_c_result = subprocess.run(
                            stage_c_command,
                            cwd=str(ROOT),
                            env=stage_c_env,
                            check=False,
                        )
                        if stage_c_result.returncode == 0:
                            print(
                                f"Stage C completed: campaign={campaign['campaign_id']}"
                            )
                        else:
                            stage_c_failures += 1
                            print(
                                f"Stage C FAILED: campaign={campaign['campaign_id']} "
                                f"exit_code={stage_c_result.returncode}"
                            )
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
