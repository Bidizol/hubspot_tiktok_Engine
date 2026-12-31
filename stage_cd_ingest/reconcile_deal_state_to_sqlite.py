#!/usr/bin/env python3
"""Reconcile verified Supabase deal outcomes into the local SQLite lead queue.

A Supabase hubspot_deal_id is considered verified only when deal_status is
'created' and processed_at is non-null. Pending/retry/processing rows never
promote a stored ID into SQLite.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from supabase import create_client

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "stage_a_comment_count" / "tiktok_metrics.db"


def acquire_lock():
    handle = (ROOT / "pipeline.lock").open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise RuntimeError("Another pipeline process owns the global lock")
    return handle


def reconcile(conn: sqlite3.Connection, sb: Any) -> dict[str, int]:
    local = list(conn.execute(
        "SELECT id, campaign_id, external_id FROM comment_leads "
        "WHERE sync_status = 'synced' AND supabase_lead_id IS NOT NULL"
    ))
    campaign_ids = sorted({str(row["campaign_id"]) for row in local})
    if not campaign_ids:
        return {"local_leads": 0, "remote_rows": 0, "updated": 0, "missing_remote": 0}

    remote_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for offset in range(0, len(campaign_ids), 100):
        batch_ids = campaign_ids[offset:offset + 100]
        start = 0
        while True:
            rows = (
                sb.table("comment_leads")
                .select("campaign_id,external_id,deal_status,hubspot_deal_id,processed_at,retry_count,next_retry_at,last_error,error_message")
                .in_("campaign_id", batch_ids)
                .is_("deleted_at", "null")
                .range(start, start + 499)
                .execute()
            ).data or []
            for row in rows:
                key = (str(row.get("campaign_id") or ""), str(row.get("external_id") or ""))
                if all(key):
                    remote_by_key[key] = row
            if len(rows) < 500:
                break
            start += len(rows)

    now = __import__("datetime").datetime.now(
        __import__("datetime").timezone.utc
    ).isoformat()
    updated = 0
    missing = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        for row in local:
            key = (str(row["campaign_id"]), str(row["external_id"]))
            remote = remote_by_key.get(key)
            if remote is None:
                missing += 1
                continue

            remote_status = str(remote.get("deal_status") or "pending")
            remote_processed = remote.get("processed_at")
            remote_id = remote.get("hubspot_deal_id")
            verified_created = (
                remote_status == "created"
                and bool(remote_processed)
                and bool(remote_id)
            )
            # Supabase uses "created" for a verified HubSpot deal; SQLite
            # deliberately uses "completed" for that terminal success state.
            # A remote "created" row without all verification fields must not
            # promote a HubSpot ID or write a status rejected by SQLite.
            local_status = "completed" if verified_created else (
                "pending" if remote_status == "created" else remote_status
            )
            allowed_local_statuses = {"pending", "processing", "completed", "retry", "failed"}
            if local_status not in allowed_local_statuses:
                raise ValueError(
                    f"Unsupported Supabase deal_status for SQLite: {remote_status!r}"
                )
            local_deal_id = str(remote_id) if verified_created else None
            error = remote.get("last_error") or remote.get("error_message")
            conn.execute(
                """UPDATE comment_leads
                      SET deal_status = ?,
                          hubspot_deal_id = ?,
                          deal_attempts = ?,
                          next_retry_at = ?,
                          last_error = ?,
                          updated_at = ?
                    WHERE id = ?""",
                (
                    local_status,
                    local_deal_id,
                    int(remote.get("retry_count") or 0),
                    remote.get("next_retry_at"),
                    str(error)[:1000] if error else None,
                    now,
                    row["id"],
                ),
            )
            updated += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    return {
        "local_leads": len(local),
        "remote_rows": len(remote_by_key),
        "updated": updated,
        "missing_remote": missing,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Reconcile verified Supabase deal state into SQLite.")
    parser.add_argument("--db", default=str(DEFAULT_DB))
    args = parser.parse_args()
    db_path = Path(args.db).expanduser().resolve()
    if not db_path.is_file():
        print(f"ERROR: SQLite database not found: {db_path}", file=sys.stderr)
        return 2

    load_dotenv(ROOT / ".env", override=False)
    load_dotenv(override=False)
    url = os.getenv("SUPABASE_URL")
    key = os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_KEY")
    if not url or not key:
        print("ERROR: SUPABASE_URL and a Supabase key are required", file=sys.stderr)
        return 2

    lock = None
    if os.getenv("PIPELINE_LOCK_HELD") != "1":
        try:
            lock = acquire_lock()
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2

    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    try:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(comment_leads)")}
        required = {"id", "campaign_id", "external_id", "sync_status", "supabase_lead_id",
                    "deal_status", "hubspot_deal_id", "deal_attempts", "next_retry_at",
                    "last_error", "updated_at"}
        missing = required - columns
        if missing:
            raise RuntimeError("comment_leads missing columns: " + ", ".join(sorted(missing)))
        result = reconcile(conn, create_client(url, key))
        print(json.dumps(result, sort_keys=True))
        return 2 if result["missing_remote"] else 0
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        conn.close()
        if lock is not None:
            lock.close()


if __name__ == "__main__":
    raise SystemExit(main())
