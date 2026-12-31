#!/usr/bin/env python3
"""Publish all current Stage A public counts to Supabase in one batch RPC.

SQLite remains the local source of truth for the complete four-value snapshot.
Sending complete active snapshots each run makes failed syncs retry naturally;
the database function writes a row when any one of the four values changed.
"""
import os
import sqlite3
import sys

from dotenv import load_dotenv
from supabase import create_client

BASE_DIR = "/home/pi/hubspot_tiktok/stage_a_comment_count"
DB_FILE = os.path.join(BASE_DIR, "tiktok_metrics.db")

load_dotenv()


def load_publish_rows(db_file=DB_FILE):
    """Load publishable active campaign counts and engagement totals."""
    if not os.path.exists(db_file):
        sys.exit(f"FATAL: {db_file} missing")

    conn = sqlite3.connect(db_file)
    conn.row_factory = sqlite3.Row
    try:
        return list(conn.execute("""
            SELECT campaign_id, total_comments_count,
                   total_likes_count, total_shared_count, total_saved_count
              FROM campaigns_sync
             WHERE status = 'active'
               AND removed_at IS NULL
               AND deleted_at IS NULL
               AND total_comments_count IS NOT NULL
               AND total_likes_count IS NOT NULL
               AND total_shared_count IS NOT NULL
               AND total_saved_count IS NOT NULL
             ORDER BY portal_id, campaign_id
        """))
    finally:
        conn.close()


def build_payload(rows):
    """Build complete four-value snapshots; reject every partial row."""
    payload = []
    metric_columns = (
        "total_comments_count",
        "total_likes_count",
        "total_shared_count",
        "total_saved_count",
    )

    for row in rows:
        missing = [
            column for column in metric_columns
            if row[column] is None
        ]
        if missing:
            raise ValueError(
                f"Campaign {row['campaign_id']} has an incomplete public-metrics "
                f"snapshot; missing: {', '.join(missing)}"
            )

        values = {}
        for column in metric_columns:
            value = int(row[column])
            if value < 0:
                raise ValueError(
                    f"Campaign {row['campaign_id']} has invalid negative "
                    f"{column}={value}"
                )
            values[column] = value

        payload.append({
            "campaign_id": row["campaign_id"],
            **values,
        })

    return payload


def main():
    rows = load_publish_rows()

    if not rows:
        print("public-count batch: no active campaign counts to publish")
        return

    payload = build_payload(rows)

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
