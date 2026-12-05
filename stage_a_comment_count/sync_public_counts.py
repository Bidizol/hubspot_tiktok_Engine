#!/usr/bin/env python3
"""Publish all current Stage A public counts to Supabase in one batch RPC.

SQLite remains the local source of truth for counts after a campaign is first
imported. Sending all active counts each run makes failed syncs retry naturally;
the database function writes only rows whose total_comments_count changed.
"""
import os
import sqlite3
import sys

from dotenv import load_dotenv
from supabase import create_client

BASE_DIR = "/home/pi/hubspot_tiktok/stage_a_comment_count"
DB_FILE = os.path.join(BASE_DIR, "tiktok_metrics.db")

load_dotenv()


def main():
    if not os.path.exists(DB_FILE):
        sys.exit(f"FATAL: {DB_FILE} missing")

    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    rows = list(conn.execute("""
        SELECT campaign_id, total_comments_count
          FROM campaigns_sync
         WHERE removed_at IS NULL
           AND total_comments_count IS NOT NULL
         ORDER BY portal_id, campaign_id
    """))
    conn.close()

    if not rows:
        print("public-count batch: no active campaign counts to publish")
        return

    payload = [
        {
            "campaign_id": row["campaign_id"],
            "total_comments_count": int(row["total_comments_count"]),
        }
        for row in rows
    ]

    sb = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"])
    response = sb.rpc(
        "stage_a_update_public_counts",
        {"p_updates": payload},
    ).execute()

    result = response.data
    if isinstance(result, list) and len(result) == 1 and isinstance(result[0], dict):
        result = result[0]
    if not isinstance(result, dict) or not isinstance(result.get("updated_ids"), list):
        raise RuntimeError(f"Unexpected public-count RPC response: {result!r}")

    print(
        "public-count batch completed: "
        f"sent={len(payload)} "
        f"supabase_rows_changed={result.get('updated_count', len(result['updated_ids']))}"
    )


if __name__ == "__main__":
    main()
