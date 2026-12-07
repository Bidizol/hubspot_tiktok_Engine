#!/usr/bin/env python3
"""Synchronize local Stage C leads to Supabase in verified, idempotent batches.

This process does not create HubSpot deals and never updates remote deal state.
A local lead is marked synced only after its Supabase row and ID are read back.
Preview is the default; pass --apply to perform remote writes.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from supabase import create_client

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "stage_a_comment_count" / "tiktok_metrics.db"
BATCH_SIZE = 100
MAX_RETRY_SECONDS = 3600


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def acquire_pipeline_lock(root: Path):
    lock_path = root / "pipeline.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise RuntimeError(f"Another pipeline process owns the global lock: {lock_path}")
    return handle


def require_schema(conn: sqlite3.Connection) -> None:
    campaign_cols = {r["name"] for r in conn.execute("PRAGMA table_info(campaigns_sync)")}
    lead_cols = {r["name"] for r in conn.execute("PRAGMA table_info(comment_leads)")}
    required_campaign = {"campaign_id", "status", "deleted_at", "removed_at"}
    required_lead = {
        "id", "campaign_id", "external_id", "portal_id", "tiktok_username",
        "comment_text", "matched_keyword", "sync_status", "supabase_lead_id",
        "sync_attempts", "next_retry_at", "last_error", "updated_at",
    }
    if required_campaign - campaign_cols:
        raise RuntimeError("campaigns_sync missing columns: " + ", ".join(sorted(required_campaign - campaign_cols)))
    if required_lead - lead_cols:
        raise RuntimeError("comment_leads missing columns: " + ", ".join(sorted(required_lead - lead_cols)))


def fetch_active_campaign_ids(sb: Any) -> set[str]:
    active: set[str] = set()
    start = 0
    while True:
        rows = (
            sb.table("campaigns")
            .select("id")
            .eq("status", "active")
            .is_("deleted_at", "null")
            .range(start, start + 499)
            .execute()
        ).data or []
        active.update(str(row["id"]) for row in rows if row.get("id"))
        if len(rows) < 500:
            return active
        start += len(rows)


def fetch_local_pending(conn: sqlite3.Connection, active_ids: set[str], now: str, limit: int | None = None) -> list[sqlite3.Row]:
    if not active_ids:
        return []
    sql = """
        SELECT l.id, l.campaign_id, l.external_id, l.portal_id,
               l.tiktok_username, l.comment_text, l.matched_keyword,
               l.sync_attempts
          FROM comment_leads AS l
          JOIN campaigns_sync AS c ON c.campaign_id = l.campaign_id
         WHERE l.sync_status = 'pending'
           AND lower(trim(COALESCE(c.status, ''))) = 'active'
           AND c.deleted_at IS NULL
           AND c.removed_at IS NULL
           AND (l.next_retry_at IS NULL OR l.next_retry_at <= ?)
         ORDER BY l.created_at, l.id
    """
    rows = list(conn.execute(sql, (now,)))
    eligible = [row for row in rows if str(row["campaign_id"]) in active_ids]
    return eligible[:limit] if limit is not None else eligible


def mark_batch_failure(conn: sqlite3.Connection, rows: list[sqlite3.Row], error: str, now: datetime) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        for row in rows:
            attempts = int(row["sync_attempts"] or 0) + 1
            delay = min(MAX_RETRY_SECONDS, 60 * (2 ** min(attempts - 1, 6)))
            retry_at = iso_utc(now + timedelta(seconds=delay))
            conn.execute(
                """UPDATE comment_leads
                      SET sync_attempts = sync_attempts + 1,
                          next_retry_at = ?, last_error = ?, updated_at = ?
                    WHERE id = ? AND sync_status = 'pending'""",
                (retry_at, error[:1000], iso_utc(now), row["id"]),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def mark_verified(conn: sqlite3.Connection, row: sqlite3.Row, remote_id: str, now: str) -> None:
    conn.execute(
        """UPDATE comment_leads
              SET sync_status = 'synced',
                  supabase_lead_id = ?,
                  sync_attempts = sync_attempts + 1,
                  next_retry_at = NULL,
                  last_error = NULL,
                  updated_at = ?
            WHERE id = ? AND sync_status = 'pending'""",
        (remote_id, now, row["id"]),
    )


def sync_batch(sb: Any, conn: sqlite3.Connection, campaign_id: str, rows: list[sqlite3.Row], now: datetime) -> tuple[int, int]:
    payload = [
        {
            "campaign_id": campaign_id,
            "external_id": row["external_id"],
            "tiktok_username": row["tiktok_username"],
            "comment_text": row["comment_text"],
            "matched_keyword": row["matched_keyword"],
        }
        for row in rows
    ]
    try:
        # Ignore conflicts on the stable identity. This does not update an
        # existing row, so deal_status, HubSpot IDs and processed_at are kept.
        sb.table("comment_leads").upsert(
            payload,
            on_conflict="campaign_id,external_id",
            ignore_duplicates=True,
        ).execute()

        remote = (
            sb.table("comment_leads")
            .select("id,external_id")
            .eq("campaign_id", campaign_id)
            .in_("external_id", [row["external_id"] for row in rows])
            .execute()
        ).data or []
        by_external = {
            str(item["external_id"]): str(item["id"])
            for item in remote
            if item.get("external_id") and item.get("id")
        }
        stamp = iso_utc(now)
        conn.execute("BEGIN IMMEDIATE")
        verified = 0
        try:
            for row in rows:
                remote_id = by_external.get(str(row["external_id"]))
                if remote_id:
                    mark_verified(conn, row, remote_id, stamp)
                    verified += 1
            conn.commit()
        except Exception:
            conn.rollback()
            raise

        missing = len(rows) - verified
        if missing:
            missing_rows = [r for r in rows if str(r["external_id"]) not in by_external]
            mark_batch_failure(
                conn,
                missing_rows,
                "Supabase write completed but remote verification did not find every lead",
                now,
            )
        return verified, missing
    except Exception as exc:
        # A verification failure must not mark any unverified row as synced.
        pending = [
            r for r in rows
            if conn.execute(
                "SELECT sync_status FROM comment_leads WHERE id = ?", (r["id"],)
            ).fetchone()[0] == "pending"
        ]
        if pending:
            mark_batch_failure(conn, pending, f"{type(exc).__name__}: {exc}", now)
        return 0, len(pending)


def run_sync(conn: sqlite3.Connection, sb: Any, *, apply: bool, limit: int | None = None) -> dict[str, int]:
    require_schema(conn)
    now = utc_now()
    active_ids = fetch_active_campaign_ids(sb)
    rows = fetch_local_pending(conn, active_ids, iso_utc(now), limit)
    grouped: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        grouped[str(row["campaign_id"])].append(row)

    summary = {"active_campaigns": len(active_ids), "eligible_local_leads": len(rows),
               "batches": 0, "verified_synced": 0, "unverified_or_failed": 0}
    if not apply:
        summary["batches"] = sum((len(group) + BATCH_SIZE - 1) // BATCH_SIZE for group in grouped.values())
        return summary

    for campaign_id, campaign_rows in grouped.items():
        for offset in range(0, len(campaign_rows), BATCH_SIZE):
            batch = campaign_rows[offset:offset + BATCH_SIZE]
            verified, failed = sync_batch(sb, conn, campaign_id, batch, utc_now())
            summary["batches"] += 1
            summary["verified_synced"] += verified
            summary["unverified_or_failed"] += failed
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Batch-sync pending local Stage C leads to Supabase.")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="SQLite database path")
    parser.add_argument("--limit", type=int, help="maximum number of local leads to consider")
    parser.add_argument("--apply", action="store_true", help="perform Supabase writes; default is preview only")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")

    db_path = Path(args.db).expanduser().resolve()
    if not db_path.is_file():
        print(f"ERROR: SQLite database not found: {db_path}", file=sys.stderr)
        return 2

    load_dotenv()
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key:
        print("ERROR: SUPABASE_URL and SUPABASE_KEY must be configured", file=sys.stderr)
        return 2

    lock = None
    if args.apply and os.environ.get("PIPELINE_LOCK_HELD") != "1":
        try:
            lock = acquire_pipeline_lock(ROOT)
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2

    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    try:
        sb = create_client(url, key)
        summary = run_sync(conn, sb, apply=args.apply, limit=args.limit)
        print(json.dumps({"mode": "apply" if args.apply else "preview", **summary}, sort_keys=True))
        return 2 if summary["unverified_or_failed"] else 0
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        conn.close()
        if lock is not None:
            lock.close()


if __name__ == "__main__":
    raise SystemExit(main())
