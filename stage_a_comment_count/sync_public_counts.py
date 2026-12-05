#!/usr/bin/env python3
"""Publish pending Stage A public-count changes to Supabase in one RPC request."""
import json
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
    pending = list(conn.execute("""
        SELECT campaign_id, last_comment_count, total_comments_count,
               last_count_checked_at
          FROM campaigns_sync
         WHERE removed_at IS NULL
           AND count_sync_pending=1
           AND change_detected=1
         ORDER BY portal_id, campaign_id
    """))

    if not pending:
        print("public-count batch: no pending changes")
        conn.close()
        return

    payload = []
    for row in pending:
        if row["total_comments_count"] is None or row["last_count_checked_at"] is None:
            print(f"SKIP invalid pending count state: {row['campaign_id']}")
            continue
        payload.append({
            "campaign_id": row["campaign_id"],
            "last_comment_count": (
                int(row["last_comment_count"])
                if row["last_comment_count"] is not None else 0
            ),
            "total_comments_count": int(row["total_comments_count"]),
            "checked_at": row["last_count_checked_at"],
        })

    if not payload:
        print("public-count batch: no valid pending records; all remain pending")
        conn.close()
        return

    print(f"public-count batch: publishing {len(payload)} campaign update(s)")
    try:
        sb = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"])
        response = sb.rpc(
            "stage_a_update_public_counts",
            {"p_updates": payload},
        ).execute()

        result = response.data
        if isinstance(result, list) and len(result) == 1 and isinstance(result[0], dict):
            result = result[0]
        if not isinstance(result, dict) or not isinstance(result.get("updated_ids"), list):
            raise RuntimeError(f"Unexpected RPC response: {result!r}")

        updated_ids = {str(value) for value in result["updated_ids"]}
        if updated_ids:
            placeholders = ",".join("?" for _ in updated_ids)
            conn.execute(
                f"""UPDATE campaigns_sync
                       SET count_sync_pending=0, count_synced_at=?
                     WHERE campaign_id IN ({placeholders})""",
                [__import__("datetime").datetime.now(
                    __import__("datetime").timezone.utc
                ).isoformat(), *sorted(updated_ids)],
            )
            conn.commit()

        not_updated = sorted(
            row["campaign_id"] for row in pending
            if row["campaign_id"] not in updated_ids
        )
        print(
            f"public-count batch: confirmed={len(updated_ids)} "
            f"still_pending={len(not_updated)}"
        )
        if not_updated:
            print("  no matching Supabase row (or row not updateable): " +
                  ", ".join(not_updated))
    except Exception as exc:
        # Do not clear pending flags. The next Stage A run retries the batch.
        print(f"ERROR: public-count batch failed; records remain pending: {exc}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
