#!/usr/bin/env python3
"""Stage C: identify keyword-matching TikTok comments from Stage B JSON.

This module is deliberately SQLite-only. It never calls Supabase or HubSpot.
It validates campaign identity, reads the canonical Content/<portal>/<name>.json
file, and idempotently records one local lead per TikTok comment.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ignore_list_store import record_processed_comment_ids
from keyword_matching import matching_keywords, parse_keywords

DEFAULT_DB = ROOT / "stage_a_comment_count" / "tiktok_metrics.db"
DEFAULT_CONTENT_DIR = ROOT / "Content"
ACTIVE_STATUS = "active"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def safe_component(value: Any, label: str) -> str:
    value = str(value if value is not None else "")
    if not value or value in {".", ".."} or any(c in value for c in ("/", "\\", "\x00")):
        raise ValueError(f"Unsafe {label}: {value!r}")
    return value


def comment_external_id(campaign_id: str, comment: dict[str, Any]) -> str:
    """Preserve the existing Supabase uniqueness rule for campaign/user/text."""
    username = str(comment.get("username") or "").strip()
    identity_user = username or str(comment.get("user_id") or "unknown").strip()
    text = str(comment.get("text") or "").strip()
    if not text:
        raise ValueError("Comment is missing text required for stable lead identity")
    # The existing Supabase unique_comment_per_campaign index is
    # (campaign_id, tiktok_username, comment_text). Matching this hash to that
    # key avoids conflicts with existing records during the migration period.
    return hashlib.sha256(
        f"{campaign_id}:{identity_user}:{text}".encode("utf-8")
    ).hexdigest()[:32]


def matching_keywords(text: str, keywords: list[str]) -> list[str]:
    """Match whole words or phrases, not arbitrary substrings.

    Whitespace inside a configured phrase may span spaces, tabs, or newlines.
    Unicode-aware word boundaries prevent e.g. "how" matching "show" or
    "somehow", while still matching punctuation-delimited words such as
    "#how" and "how?".
    """
    folded = text.casefold()
    matched: list[str] = []
    for keyword in keywords:
        tokens = keyword.casefold().split()
        if not tokens:
            continue
        pattern = re.compile(
            r"(?<!\w)" + r"\s+".join(re.escape(token) for token in tokens) + r"(?!\w)"
        )
        if pattern.search(folded):
            matched.append(keyword)
    return matched


def require_schema(conn: sqlite3.Connection) -> None:
    campaign_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(campaigns_sync)")
    }
    required = {
        "campaign_id", "portal_id", "name", "keywords", "status",
        "deleted_at", "removed_at", "scrape_status", "scrape_output_file",
    }
    missing = sorted(required - campaign_columns)
    if missing:
        raise RuntimeError(
            "campaigns_sync is missing required columns: " + ", ".join(missing)
        )

    lead_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='comment_leads'"
    ).fetchone()
    if lead_table is None:
        raise RuntimeError(
            "Local comment_leads table is missing. Run migrate_stage_c.py first."
        )

    lead_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(comment_leads)")
    }
    lead_required = {
        "campaign_id", "external_id", "tiktok_comment_id", "portal_id",
        "tiktok_username", "comment_text", "matched_keyword", "sync_status",
        "deal_status", "supabase_lead_id", "hubspot_deal_id", "created_at",
        "updated_at",
    }
    missing = sorted(lead_required - lead_columns)
    if missing:
        raise RuntimeError(
            "comment_leads is missing required columns: " + ", ".join(missing)
        )

    stage_columns = {
        "stage_c_status", "stage_c_error", "stage_c_processed_at",
        "matching_comments_count", "new_leads_count",
    }
    missing = sorted(stage_columns - campaign_columns)
    if missing:
        raise RuntimeError(
            "campaigns_sync is missing Stage C columns: " + ", ".join(missing)
        )

    ignore_tables = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    required_ignore_tables = {"ignore_list_scopes", "ignore_list_comment_ids"}
    missing_ignore = sorted(required_ignore_tables - ignore_tables)
    if missing_ignore:
        raise RuntimeError(
            "SQLite Ignore List schema is missing: " + ", ".join(missing_ignore)
            + ". Apply schema migration v3 before running Stage C."
        )


def campaign_json_path(campaign: sqlite3.Row, content_dir: Path) -> Path:
    portal_id = safe_component(campaign["portal_id"], "portal_id")
    name = safe_component(campaign["name"], "campaign name")
    root = content_dir.resolve()
    if content_dir.is_symlink() or (content_dir.exists() and not content_dir.is_dir()):
        raise RuntimeError(f"Content root is not a safe directory: {content_dir}")

    portal_dir = content_dir / portal_id
    if portal_dir.is_symlink() or (portal_dir.exists() and not portal_dir.is_dir()):
        raise RuntimeError(f"Portal directory is not a safe directory: {portal_dir}")

    expected = portal_dir / f"{name}.json"
    stored = str(campaign["scrape_output_file"] or "").strip()
    if stored:
        stored_path = Path(stored)
        if not stored_path.is_absolute():
            stored_path = root / stored_path
        if stored_path.resolve() != expected.resolve():
            raise RuntimeError(
                "SQLite scrape_output_file does not match the canonical campaign path: "
                f"{stored_path} != {expected}"
            )

    if expected.is_symlink() or not expected.is_file():
        raise FileNotFoundError(f"Stage B campaign JSON is missing or unsafe: {expected}")
    if not expected.resolve().is_relative_to(root):
        raise RuntimeError(f"Campaign JSON resolves outside Content/: {expected}")
    return expected


def load_and_validate_json(path: Path, campaign: sqlite3.Row) -> list[dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read valid campaign JSON {path}: {exc}") from exc

    if not isinstance(payload, dict):
        raise ValueError("Campaign JSON root must be an object")
    metadata = payload.get("_campaign")
    comments = payload.get("comments")
    if not isinstance(metadata, dict) or not isinstance(comments, list):
        raise ValueError("Campaign JSON must contain _campaign object and comments array")

    expected = {
        "campaign_id": str(campaign["campaign_id"]),
        "portal_id": str(campaign["portal_id"]),
        "name": str(campaign["name"]),
    }
    for key, value in expected.items():
        if str(metadata.get(key, "")) != value:
            raise ValueError(
                f"Campaign JSON identity mismatch for {key}: "
                f"{metadata.get(key)!r} != {value!r}"
            )

    video_id = str(metadata.get("video_id") or "").strip()
    if not video_id:
        raise ValueError("Campaign JSON metadata is missing video_id")

    valid: list[dict[str, Any]] = []
    for index, comment in enumerate(comments):
        if not isinstance(comment, dict):
            raise ValueError(f"Comment at index {index} is not an object")
        if str(comment.get("video_id") or "") != video_id:
            raise ValueError(
                f"Comment at index {index} has a missing or mismatched video_id"
            )
        if not isinstance(comment.get("text"), str) or not comment["text"].strip():
            continue
        valid.append(comment)
    return valid


def select_campaigns(
    conn: sqlite3.Connection,
    campaign_id: str | None = None,
) -> list[sqlite3.Row]:
    sql = """
        SELECT campaign_id, portal_id, name, keywords, status, deleted_at,
               removed_at, scrape_status, scrape_output_file, stage_c_status
          FROM campaigns_sync
         WHERE lower(trim(COALESCE(status, ''))) = 'active'
           AND deleted_at IS NULL
           AND removed_at IS NULL
           AND scrape_status = 'completed'
    """
    params: tuple[Any, ...] = ()
    if campaign_id:
        sql += " AND campaign_id = ?"
        params = (campaign_id,)
    else:
        sql += " AND COALESCE(stage_c_status, 'pending') IN ('pending', 'failed')"
    sql += " ORDER BY portal_id, name, campaign_id"
    return list(conn.execute(sql, params))


def process_campaign(
    conn: sqlite3.Connection,
    campaign: sqlite3.Row,
    content_dir: Path,
    dry_run: bool = False,
) -> dict[str, int | str]:
    keywords = parse_keywords(campaign["keywords"])
    if not keywords:
        raise ValueError("Campaign has no valid configured keywords")

    path = campaign_json_path(campaign, content_dir)
    comments = load_and_validate_json(path, campaign)

    matched: list[tuple[dict[str, Any], list[str], str]] = []
    for comment in comments:
        text = comment["text"].strip()
        found = matching_keywords(text, keywords)
        if not found:
            continue
        external_id = comment_external_id(str(campaign["campaign_id"]), comment)
        matched.append((comment, found, external_id))

    if dry_run:
        return {
            "campaign": str(campaign["name"]),
            "comments_read": len(comments),
            "matching_comments": len(matched),
            "new_local_leads": 0,
        }

    now = utc_now()
    inserted = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """
            UPDATE campaigns_sync
               SET stage_c_status = 'processing',
                   stage_c_error = NULL
             WHERE campaign_id = ?
            """,
            (campaign["campaign_id"],),
        )

        for comment, found, external_id in matched:
            cursor = conn.execute(
                """
                INSERT INTO comment_leads (
                    campaign_id, external_id, tiktok_comment_id, portal_id,
                    tiktok_username, comment_text, matched_keyword,
                    sync_status, deal_status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 'pending', ?, ?)
                ON CONFLICT(campaign_id, external_id) DO NOTHING
                """,
                (
                    campaign["campaign_id"],
                    external_id,
                    str(comment.get("comment_id") or "") or None,
                    campaign["portal_id"],
                    (
                        str(comment.get("username") or "").strip()
                        or f"unknown:{str(comment.get('user_id') or 'user')}"
                    ),
                    comment["text"].strip(),
                    ", ".join(found),
                    now,
                    now,
                ),
            )
            inserted += max(cursor.rowcount, 0)

        # Commit processed TikTok IDs in the same transaction as the local leads.
        # Stage B may exclude only IDs that Stage C has successfully recorded.
        video_id = str(comments[0].get("video_id") or "").strip() if comments else ""
        if video_id:
            record_processed_comment_ids(
                conn,
                video_id,
                keywords,
                (comment.get("comment_id") for comment, _found, _external_id in matched),
                now_utc=now,
            )

        # This campaign field is a cumulative total of unique local leads.
        # The per-run delta is returned separately as new_local_leads.
        lead_count = conn.execute(
            "SELECT COUNT(*) FROM comment_leads WHERE campaign_id = ?",
            (campaign["campaign_id"],),
        ).fetchone()[0]

        conn.execute(
            """
            UPDATE campaigns_sync
               SET stage_c_status = 'completed',
                   stage_c_error = NULL,
                   stage_c_processed_at = ?,
                   matching_comments_count = ?,
                   new_leads_count = ?
             WHERE campaign_id = ?
            """,
            (now, len(matched), lead_count, campaign["campaign_id"]),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    return {
        "campaign": str(campaign["name"]),
        "comments_read": len(comments),
        "matching_comments": len(matched),
        "new_local_leads": inserted,
        "total_local_leads": lead_count,
    }


def acquire_pipeline_lock(root: Path):
    lock_path = root / "pipeline.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise RuntimeError(f"Another pipeline stage owns the global lock: {lock_path}")
    return handle


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Identify keyword-matching leads from Stage B campaign JSON."
    )
    parser.add_argument("--db", default=str(DEFAULT_DB), help="SQLite database path")
    parser.add_argument("--content-dir", default=str(DEFAULT_CONTENT_DIR))
    parser.add_argument("--campaign-id", help="Process only this active, completed campaign")
    parser.add_argument("--dry-run", action="store_true", help="Read and match without database writes")
    args = parser.parse_args()

    db_path = Path(args.db).expanduser().resolve()
    content_dir = Path(args.content_dir).expanduser()
    if not db_path.is_file():
        print(f"ERROR: SQLite database not found: {db_path}", file=sys.stderr)
        return 2

    lock_handle = None
    if not args.dry_run and os.environ.get("PIPELINE_LOCK_HELD") != "1":
        try:
            lock_handle = acquire_pipeline_lock(ROOT)
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2

    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    failures = 0
    try:
        require_schema(conn)
        queue = select_campaigns(conn, args.campaign_id)
        print(f"Stage C queue: {len(queue)} campaign(s); dry_run={args.dry_run}")

        for index, campaign in enumerate(queue, 1):
            try:
                result = process_campaign(conn, campaign, content_dir, args.dry_run)
                print(f"[{index}/{len(queue)}] {json.dumps(result, ensure_ascii=False)}")
            except Exception as exc:
                failures += 1
                message = f"{type(exc).__name__}: {str(exc)[:800]}"
                if not args.dry_run:
                    conn.execute(
                        """
                        UPDATE campaigns_sync
                           SET stage_c_status = 'failed',
                               stage_c_error = ?
                         WHERE campaign_id = ?
                        """,
                        (message, campaign["campaign_id"]),
                    )
                    conn.commit()
                print(
                    f"[{index}/{len(queue)}] Stage C FAILED "
                    f"campaign={campaign['campaign_id']}: {message}",
                    file=sys.stderr,
                )

        if failures:
            return 2
        print("Stage C completed." if queue else "Stage C: no eligible campaigns.")
        return 0
    finally:
        conn.close()
        if lock_handle is not None:
            lock_handle.close()


if __name__ == "__main__":
    raise SystemExit(main())
