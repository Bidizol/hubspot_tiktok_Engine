#!/usr/bin/env python3
"""ISOLATED: sync active campaigns Supabase -> local SQLite COPY,
and append every field-level change to campaign_changes.
Writes ONLY to ./tiktok_metrics.db. Idempotent. Flock-guarded."""
import os, re, sys, fcntl, sqlite3
from datetime import datetime, timezone
from dotenv import load_dotenv
from supabase import create_client

load_dotenv()

BASE_DIR = "/home/pi/hubspot_tiktok/stage_a_comment_count"
DB_FILE  = os.path.join(BASE_DIR, "tiktok_metrics.db")
LOCK_FILE = os.path.join(BASE_DIR, "sync.lock")

SEL = "id,portal_id,name,url,keywords,expire_date,total_comments_count,status,deleted_at"

TIKTOK_CANON = re.compile(r'^(https?://(?:www\.)?tiktok\.com/@[^/]+/video/\d+)')
def canon(u: str) -> str:
    m = TIKTOK_CANON.match((u or "").strip())
    return m.group(1) if m else (u or "").strip()

def fetch_active(sb):
    rows, start = [], 0
    while True:
        page = (sb.table("campaigns").select(SEL)
                  .eq("status","active").is_("deleted_at","null")
                  .ilike("url","%tiktok.com%")
                  .range(start, start+999).execute()).data
        if not page: break
        rows += page; start += len(page)
        if len(page) < 1000: break
    return rows

def log_change(conn, campaign_id, portal_id, field, old, new, now):
    conn.execute("""
        INSERT INTO campaign_changes
          (campaign_id, portal_id, field, old_value, new_value, detected_at)
        VALUES (?,?,?,?,?,?)
    """, (campaign_id, portal_id, field, old, new, now))

def require_schema(conn):
    """Validate the migrated Stage A schema; runtime stages never run DDL."""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(campaigns_sync)")}
    required = {
        "campaign_id", "portal_id", "name", "url", "keywords", "expire_date",
        "total_comments_count", "status", "deleted_at", "synced_at", "removed_at",
    }
    missing = sorted(required - columns)
    if missing:
        raise RuntimeError(
            "campaigns_sync schema is incomplete: " + ", ".join(missing)
            + ". Run stage_a_comment_count/migrate_sqlite.py first."
        )
    for table in ("campaign_changes", "metrics_v2"):
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        if not exists:
            raise RuntimeError(f"Required Stage A table is missing: {table}")


def main():
    if not os.path.exists(DB_FILE):
        sys.exit(f"FATAL: {DB_FILE} missing")

    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("FATAL: another sync_campaigns.py is running. Aborting.")

    sb  = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"])
    raw = fetch_active(sb)
    now = datetime.now(timezone.utc).isoformat()

    incoming = {}
    for r in raw:
        incoming[r["id"]] = {
            "campaign_id": r["id"],
            "portal_id":   r["portal_id"],
            "name":        r.get("name") or "",
            "url":         canon(r["url"]),
            "keywords":    r.get("keywords") or "",
            "expire_date": r.get("expire_date"),
            "total_comments_count": int(r.get("total_comments_count") or 0),
            "status": "active",
            "deleted_at": None,
        }

    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    require_schema(conn)
    existing = {row["campaign_id"]: dict(row)
                for row in conn.execute("SELECT * FROM campaigns_sync")}

    added = updated = removed = 0
    n_field_changes = 0

    for cid, inc in incoming.items():
        if cid not in existing:
            conn.execute("""
                INSERT INTO campaigns_sync
                  (campaign_id,portal_id,name,url,keywords,expire_date,
                   total_comments_count,status,deleted_at,synced_at,removed_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,NULL)
            """, (inc["campaign_id"], inc["portal_id"], inc["name"],
                  inc["url"], inc["keywords"], inc["expire_date"],
                  inc["total_comments_count"], inc["status"], inc["deleted_at"], now))
            log_change(conn, cid, inc["portal_id"], "created", None,
                       inc["name"], now)
            added += 1
            continue

        cur = existing[cid]

        # This query contains only Supabase-active, non-deleted campaigns.
        # Persist that authoritative status even when no other fields changed.
        conn.execute(
            "UPDATE campaigns_sync SET status=?, deleted_at=NULL WHERE campaign_id=?",
            ("active", cid),
        )

        # On the first Stage A observation for an existing campaign, seed the
        # local count from Supabase. Once Stage A has a successful observation,
        # SQLite owns the current count and must not be overwritten by this sync.
        has_successful_observation = conn.execute(
            "SELECT 1 FROM metrics_v2 WHERE campaign_id=? AND status='ok' LIMIT 1",
            (cid,)
        ).fetchone()
        if not has_successful_observation:
            conn.execute(
                "UPDATE campaigns_sync SET total_comments_count=? WHERE campaign_id=?",
                (inc["total_comments_count"], cid)
            )

        diffs = []
        for f in ("name","keywords","url","expire_date","portal_id"):
            o = cur.get(f)
            n = inc[f]
            if f == "name" and (o or "") != n:
                diffs.append((f, o, n))
            elif f == "keywords" and (o or "") != n:
                diffs.append((f, o, n))
            elif f in ("url","expire_date","portal_id") and o != n:
                diffs.append((f, o, n))

        if cur["removed_at"] is not None:
            # it came back
            log_change(conn, cid, inc["portal_id"], "created",
                       None, inc["name"], now)
            diffs.append(("removed_at", cur["removed_at"], None))

        if diffs:
            for f, o, n in diffs:
                log_change(conn, cid, inc["portal_id"], f, o, n, now)
                n_field_changes += 1
            conn.execute("""
                UPDATE campaigns_sync
                   SET portal_id=?, name=?, url=?, keywords=?, expire_date=?,
                       status=?, deleted_at=NULL, synced_at=?, removed_at=NULL
                 WHERE campaign_id=?
            """, (inc["portal_id"], inc["name"], inc["url"], inc["keywords"],
                  inc["expire_date"], inc["status"], now, cid))
            updated += 1

    for cid, cur in existing.items():
        if cid not in incoming and cur["removed_at"] is None:
            conn.execute("UPDATE campaigns_sync SET removed_at=? WHERE campaign_id=?",
                         (now, cid))
            log_change(conn, cid, cur["portal_id"], "removed",
                       cur["name"], None, now)
            removed += 1

    conn.commit()
    conn.close()
    fcntl.flock(lock, fcntl.LOCK_UN)
    lock.close()

    print(f"sync at {now}")
    print(f"  incoming={len(incoming)} existing={len(existing)}")
    print(f"  added={added}  updated={updated}  removed={removed}  field_changes={n_field_changes}")

if __name__ == "__main__":
    main()
