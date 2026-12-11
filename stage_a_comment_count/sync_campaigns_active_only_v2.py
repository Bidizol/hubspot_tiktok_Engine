#!/usr/bin/env python3
"""Mirror active TikTok campaign metadata from Supabase into local SQLite.

Only active, non-deleted campaigns are operational Stage A targets.
Previously imported campaigns that become expired/deleted are retained as
archived rows (removed_at set) so change history and local metrics remain.
Stage A owns total_comments_count after its first successful observation.
"""
import os
import sys
import argparse
import fcntl
import sqlite3
from datetime import datetime, timezone

from dotenv import load_dotenv
from supabase import create_client

load_dotenv()

BASE_DIR = "/home/pi/hubspot_tiktok/stage_a_comment_count"
DB_FILE = os.path.join(BASE_DIR, "tiktok_metrics.db")
LOCK_FILE = os.path.join(BASE_DIR, "sync.lock")
PAGE_SIZE = 1000

# Only these fields represent meaningful campaign changes for customer alerts.
# Internal metadata timestamps and lifecycle bookkeeping still synchronize locally.
NOTIFICATION_FIELDS = {"name", "keywords", "url", "expire_date"}

SEL = (
    "id,portal_id,name,url,keywords,expire_date,total_comments_count,"
    "status,deleted_at,created_at,updated_at"
)
METADATA_FIELDS = (
    "portal_id", "name", "url", "keywords", "expire_date",
    "status", "deleted_at", "created_at", "updated_at",
)


def fetch_campaigns(sb):
    """Fetch TikTok campaign rows from the canonical Supabase campaigns table."""
    rows = []
    start = 0
    while True:
        page = (
            sb.table("campaigns")
            .select(SEL)
            .ilike("url", "%tiktok.com%")
            .range(start, start + PAGE_SIZE - 1)
            .execute()
        ).data or []
        rows.extend(page)
        if len(page) < PAGE_SIZE:
            break
        start += len(page)
    return rows


def log_change(conn, campaign_id, portal_id, field, old, new, now):
    conn.execute(
        """
        INSERT INTO campaign_changes
          (campaign_id, portal_id, field, old_value, new_value, detected_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (campaign_id, portal_id, field, old, new, now),
    )


def normalize_row(row):
    """Preserve Supabase metadata values; do not rewrite/strip campaign URLs."""
    return {
        "campaign_id": str(row["id"]),
        "portal_id": str(row["portal_id"]),
        "name": row.get("name") or "",
        "url": row["url"],
        "keywords": row.get("keywords") or "",
        "expire_date": row.get("expire_date"),
        "status": row.get("status"),
        "deleted_at": row.get("deleted_at"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "total_comments_count": int(row.get("total_comments_count") or 0),
    }


def sync_campaign_rows(conn, raw_rows, now):
    """Apply a fetched snapshot in one SQLite transaction; returns counters."""
    all_rows = {}
    active_rows = {}

    for raw in raw_rows:
        row = normalize_row(raw)
        cid = row["campaign_id"]
        if cid in all_rows:
            raise RuntimeError(f"Duplicate campaign id in Supabase response: {cid}")
        all_rows[cid] = row
        if row["status"] == "active" and row["deleted_at"] is None:
            if not row["url"]:
                raise RuntimeError(f"Active campaign has an empty URL: {cid}")
            active_rows[cid] = row

    # Validate the same uniqueness rule as SQLite before writing anything.
    unique_pairs = {}
    for cid, row in active_rows.items():
        pair = (row["portal_id"], row["url"])
        other = unique_pairs.get(pair)
        if other is not None and other != cid:
            raise RuntimeError(
                f"Duplicate active (portal_id, url) in Supabase: {pair!r} "
                f"for {other} and {cid}"
            )
        unique_pairs[pair] = cid

    existing = {
        r["campaign_id"]: dict(r)
        for r in conn.execute("SELECT * FROM campaigns_sync")
    }

    added = updated = archived = restored = unchanged = 0
    field_changes = 0

    conn.execute("BEGIN IMMEDIATE")
    try:
        # Upsert only active campaigns. Inactive campaigns never become new
        # operational SQLite campaign rows.
        for cid, inc in active_rows.items():
            cur = existing.get(cid)

            if cur is None:
                conn.execute(
                    """
                    INSERT INTO campaigns_sync
                      (campaign_id, portal_id, name, url, keywords, expire_date,
                       status, deleted_at, created_at, updated_at,
                       total_comments_count, synced_at, removed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        cid, inc["portal_id"], inc["name"], inc["url"],
                        inc["keywords"], inc["expire_date"], inc["status"],
                        inc["deleted_at"], inc["created_at"], inc["updated_at"],
                        inc["total_comments_count"], now,
                    ),
                )
                log_change(conn, cid, inc["portal_id"], "created", None, inc["name"], now)
                added += 1
                continue

            diffs = []
            for field in METADATA_FIELDS:
                old = cur.get(field)
                new = inc[field]
                if field in ("name", "keywords") and (old or "") == (new or ""):
                    continue
                if old != new:
                    diffs.append((field, old, new))

            was_archived = cur.get("removed_at") is not None
            if was_archived:
                # A campaign returning to active is a meaningful lifecycle event.
                log_change(conn, cid, inc["portal_id"], "created", None, inc["name"], now)
                diffs.append(("removed_at", cur.get("removed_at"), None))

            # SQLite owns the count after Stage A has successfully observed it.
            # Before that first successful observation, seed from Supabase.
            has_success = conn.execute(
                """
                SELECT 1 FROM metrics_v2
                 WHERE campaign_id = ? AND status = 'ok'
                 LIMIT 1
                """,
                (cid,),
            ).fetchone()
            count_value = cur.get("total_comments_count")
            if not has_success:
                count_value = inc["total_comments_count"]

            if diffs or count_value != cur.get("total_comments_count"):
                for field, old, new in diffs:
                    if field in NOTIFICATION_FIELDS:
                        log_change(conn, cid, inc["portal_id"], field, old, new, now)
                        field_changes += 1

                conn.execute(
                    """
                    UPDATE campaigns_sync
                       SET portal_id = ?, name = ?, url = ?, keywords = ?,
                           expire_date = ?, status = ?, deleted_at = ?,
                           created_at = ?, updated_at = ?, total_comments_count = ?,
                           synced_at = ?, removed_at = NULL
                     WHERE campaign_id = ?
                    """,
                    (
                        inc["portal_id"], inc["name"], inc["url"], inc["keywords"],
                        inc["expire_date"], inc["status"], inc["deleted_at"],
                        inc["created_at"], inc["updated_at"], count_value,
                        now, cid,
                    ),
                )
                updated += 1
                if was_archived:
                    restored += 1
            else:
                conn.execute(
                    "UPDATE campaigns_sync SET synced_at = ? WHERE campaign_id = ?",
                    (now, cid),
                )
                unchanged += 1

        # Archive rows that are no longer active. Never add inactive campaigns
        # that were not previously in the local operational table.
        for cid, cur in existing.items():
            if cid in active_rows:
                continue

            remote = all_rows.get(cid)
            if remote is not None:
                archive_fields = {field: remote[field] for field in METADATA_FIELDS}
            else:
                archive_fields = {field: cur.get(field) for field in METADATA_FIELDS}
                archive_fields["status"] = "missing"

            archive_diffs = []
            for field, new_value in archive_fields.items():
                old_value = cur.get(field)
                if field in ("name", "keywords") and (old_value or "") == (new_value or ""):
                    continue
                if old_value != new_value:
                    archive_diffs.append((field, old_value, new_value))

            for field, old_value, new_value in archive_diffs:
                if field in NOTIFICATION_FIELDS:
                    log_change(conn, cid, cur["portal_id"], field, old_value, new_value, now)
                    field_changes += 1

            if cur.get("removed_at") is None:
                log_change(conn, cid, cur["portal_id"], "removed", cur.get("name"), None, now)
                archived += 1

            conn.execute(
                """
                UPDATE campaigns_sync
                   SET portal_id = ?, name = ?, url = ?, keywords = ?,
                       expire_date = ?, status = ?, deleted_at = ?,
                       created_at = ?, updated_at = ?,
                       removed_at = COALESCE(removed_at, ?), synced_at = ?
                 WHERE campaign_id = ?
                """,
                (
                    archive_fields["portal_id"], archive_fields["name"],
                    archive_fields["url"], archive_fields["keywords"],
                    archive_fields["expire_date"], archive_fields["status"],
                    archive_fields["deleted_at"], archive_fields["created_at"],
                    archive_fields["updated_at"], now, now, cid,
                ),
            )

        conn.commit()
    except Exception:
        conn.rollback()
        raise

    return {
        "remote_campaigns": len(all_rows),
        "active_campaigns": len(active_rows),
        "existing_local": len(existing),
        "added": added,
        "updated": updated,
        "archived": archived,
        "restored": restored,
        "unchanged": unchanged,
        "field_changes": field_changes,
    }


def main():
    parser = argparse.ArgumentParser(
        description="Sync active Supabase TikTok campaigns into a local SQLite database."
    )
    parser.add_argument(
        "--db",
        default=DB_FILE,
        help="SQLite database path. Use a copied database for a safe local test.",
    )
    args = parser.parse_args()

    db_file = os.path.abspath(args.db)
    lock_file = LOCK_FILE if db_file == os.path.abspath(DB_FILE) else db_file + ".sync.lock"

    if not os.path.exists(db_file):
        sys.exit(f"FATAL: {db_file} missing")

    with open(lock_file, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("FATAL: another campaign synchronization is running. Aborting.")

        sb = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"])
        raw = fetch_campaigns(sb)
        now = datetime.now(timezone.utc).isoformat()

        conn = sqlite3.connect(db_file)
        conn.row_factory = sqlite3.Row
        try:
            result = sync_campaign_rows(conn, raw, now)
        finally:
            conn.close()

        print(f"campaign sync at {now}")
        print(f"  database={db_file}")
        for key, value in result.items():
            print(f"  {key}={value}")


if __name__ == "__main__":
    main()
