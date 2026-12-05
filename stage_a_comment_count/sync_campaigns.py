#!/usr/bin/env python3
"""Sync active Supabase campaign metadata into the local Stage A SQLite mirror."""
import os, sys, fcntl, sqlite3
from datetime import datetime, timezone
from dotenv import load_dotenv
from supabase import create_client

load_dotenv()

BASE_DIR = "/home/pi/hubspot_tiktok/stage_a_comment_count"
DB_FILE = os.path.join(BASE_DIR, "tiktok_metrics.db")
LOCK_FILE = os.path.join(BASE_DIR, "sync.lock")

SEL = (
    "id,portal_id,name,url,keywords,expire_date,last_comment_count,"
    "total_comments_count,change_detected,status,deleted_at"
)


def ensure_schema(conn):
    """Add count state and remove the old global URL uniqueness constraint.

    Campaign identity is campaign_id. Supabase permits the same TikTok URL in
    different portals, so a global UNIQUE(url) constraint is not valid here.
    The rebuild copies every existing campaign row and preserves explicit indexes.
    """
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(campaigns_sync)")
    }
    additions = {
        "last_comment_count": "INTEGER",
        "total_comments_count": "INTEGER NOT NULL DEFAULT 0",
        "change_detected": "INTEGER NOT NULL DEFAULT 0",
        "last_count_checked_at": "TEXT",
        "count_sync_pending": "INTEGER NOT NULL DEFAULT 0",
        "count_state_initialized": "INTEGER NOT NULL DEFAULT 0",
        "count_synced_at": "TEXT",
    }
    for name, definition in additions.items():
        if name not in columns:
            conn.execute(
                f"ALTER TABLE campaigns_sync ADD COLUMN {name} {definition}"
            )
    conn.commit()

    unique_url = False
    for idx in conn.execute("PRAGMA index_list(campaigns_sync)"):
        if not idx["unique"]:
            continue
        indexed_columns = [
            row["name"] for row in conn.execute(
                f"PRAGMA index_info('{idx['name']}')"
            )
        ]
        if indexed_columns == ["url"]:
            unique_url = True
            break

    if unique_url:
        saved_indexes = [
            row["sql"] for row in conn.execute("""
                SELECT sql FROM sqlite_master
                 WHERE type='index' AND tbl_name='campaigns_sync'
                   AND sql IS NOT NULL
            """)
        ]
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            CREATE TABLE campaigns_sync_new (
                campaign_id TEXT PRIMARY KEY,
                portal_id TEXT NOT NULL,
                name TEXT,
                url TEXT NOT NULL,
                expire_date TEXT,
                synced_at TEXT NOT NULL,
                removed_at TEXT,
                keywords TEXT,
                last_comment_count INTEGER,
                total_comments_count INTEGER NOT NULL DEFAULT 0,
                change_detected INTEGER NOT NULL DEFAULT 0,
                last_count_checked_at TEXT,
                count_sync_pending INTEGER NOT NULL DEFAULT 0,
                count_state_initialized INTEGER NOT NULL DEFAULT 0,
                count_synced_at TEXT
            )
        """)
        target_columns = [
            "campaign_id", "portal_id", "name", "url", "expire_date",
            "synced_at", "removed_at", "keywords", "last_comment_count",
            "total_comments_count", "change_detected", "last_count_checked_at",
            "count_sync_pending", "count_state_initialized", "count_synced_at",
        ]
        old_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(campaigns_sync)")
        }
        copy_columns = [c for c in target_columns if c in old_columns]
        cols = ",".join(copy_columns)
        conn.execute(
            f"INSERT INTO campaigns_sync_new ({cols}) SELECT {cols} FROM campaigns_sync"
        )
        conn.execute("DROP TABLE campaigns_sync")
        conn.execute("ALTER TABLE campaigns_sync_new RENAME TO campaigns_sync")
        for statement in saved_indexes:
            conn.execute(statement)
        conn.commit()


def fetch_active(sb):
    rows, start = [], 0
    while True:
        page = (
            sb.table("campaigns").select(SEL)
            .eq("status", "active").is_("deleted_at", "null")
            .ilike("url", "%tiktok.com%")
            .range(start, start + 999).execute()
        ).data
        if not page:
            break
        rows += page
        start += len(page)
        if len(page) < 1000:
            break
    return rows


def log_change(conn, campaign_id, portal_id, field, old, new, now):
    conn.execute("""
        INSERT INTO campaign_changes
          (campaign_id, portal_id, field, old_value, new_value, detected_at)
        VALUES (?,?,?,?,?,?)
    """, (campaign_id, portal_id, field, old, new, now))


def main():
    if not os.path.exists(DB_FILE):
        sys.exit(f"FATAL: {DB_FILE} missing")

    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("FATAL: another sync_campaigns.py is running. Aborting.")

    sb = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"])
    raw = fetch_active(sb)
    now = datetime.now(timezone.utc).isoformat()

    incoming = {}
    for r in raw:
        incoming[r["id"]] = {
            "campaign_id": r["id"],
            "portal_id": r["portal_id"],
            "name": r.get("name") or "",
            # Do not canonicalize: campaign_id is the key and query strings are
            # part of the stored URL. Public monitoring still fetches this URL.
            "url": (r.get("url") or "").strip(),
            "keywords": r.get("keywords") or "",
            "expire_date": r.get("expire_date"),
            "remote_last_count": r.get("last_comment_count"),
            "remote_total_count": r.get("total_comments_count") or 0,
            "remote_change_detected": bool(r.get("change_detected")),
        }

    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    ensure_schema(conn)

    existing = {
        row["campaign_id"]: dict(row)
        for row in conn.execute("SELECT * FROM campaigns_sync")
    }

    added = updated = removed = 0
    n_field_changes = 0
    count_states_reconciled = 0

    for cid, inc in incoming.items():
        if cid not in existing:
            conn.execute("""
                INSERT INTO campaigns_sync
                  (campaign_id,portal_id,name,url,keywords,expire_date,synced_at,
                   removed_at,last_comment_count,total_comments_count,change_detected,
                   count_sync_pending,count_state_initialized)
                VALUES (?,?,?,?,?,?,?,NULL,?,?,?,0,1)
            """, (
                inc["campaign_id"], inc["portal_id"], inc["name"], inc["url"],
                inc["keywords"], inc["expire_date"], now,
                inc["remote_last_count"], inc["remote_total_count"],
                int(inc["remote_change_detected"]),
            ))
            log_change(conn, cid, inc["portal_id"], "created", None, inc["name"], now)
            added += 1
            continue

        cur = existing[cid]
        diffs = []
        for field in ("name", "keywords", "url", "expire_date", "portal_id"):
            old, new = cur.get(field), inc[field]
            if field in ("name", "keywords") and (old or "") != new:
                diffs.append((field, old, new))
            elif field in ("url", "expire_date", "portal_id") and old != new:
                diffs.append((field, old, new))

        if cur["removed_at"] is not None:
            log_change(conn, cid, inc["portal_id"], "created", None, inc["name"], now)
            diffs.append(("removed_at", cur["removed_at"], None))

        # Pending local observations always win over the older cloud snapshot.
        # Once delivered, Supabase becomes the baseline again; this also lets
        # Stage A reconcile any legacy external writer of the count fields.
        if not cur.get("count_sync_pending"):
            conn.execute("""
                UPDATE campaigns_sync
                   SET last_comment_count=?, total_comments_count=?,
                       change_detected=?, count_state_initialized=1
                 WHERE campaign_id=?
            """, (
                inc["remote_last_count"], inc["remote_total_count"],
                int(inc["remote_change_detected"]), cid
            ))
            count_states_reconciled += 1

        if diffs:
            for field, old, new in diffs:
                log_change(conn, cid, inc["portal_id"], field, old, new, now)
                n_field_changes += 1
            conn.execute("""
                UPDATE campaigns_sync
                   SET portal_id=?, name=?, url=?, keywords=?, expire_date=?,
                       synced_at=?, removed_at=NULL
                 WHERE campaign_id=?
            """, (
                inc["portal_id"], inc["name"], inc["url"], inc["keywords"],
                inc["expire_date"], now, cid
            ))
            updated += 1

    for cid, cur in existing.items():
        if cid not in incoming and cur["removed_at"] is None:
            conn.execute(
                "UPDATE campaigns_sync SET removed_at=? WHERE campaign_id=?",
                (now, cid)
            )
            log_change(conn, cid, cur["portal_id"], "removed", cur["name"], None, now)
            removed += 1

    conn.commit()
    conn.close()
    fcntl.flock(lock, fcntl.LOCK_UN)
    lock.close()

    print(f"sync at {now}")
    print(f"  incoming={len(incoming)} existing={len(existing)}")
    print(
        f"  added={added} updated={updated} removed={removed} "
        f"field_changes={n_field_changes}"
    )
    print(f"  count_states_reconciled={count_states_reconciled}")


if __name__ == "__main__":
    main()
