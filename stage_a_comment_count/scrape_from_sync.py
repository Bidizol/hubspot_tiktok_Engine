#!/usr/bin/env python3
"""ISOLATED scraper. Reads targets from campaigns_sync, writes to metrics_v2
in ./tiktok_metrics.db. Never touches the live DB. Never writes Supabase.

Mirrors cage_cage.py logic (curl_cffi + safari184 + __UNIVERSAL_DATA_FOR_REHYDRATION__).
"""
import os, re, sys, json, time, random, sqlite3, argparse
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from curl_cffi import requests

BASE_DIR   = "/home/pi/hubspot_tiktok/stage_a_comment_count"
DB_FILE    = os.path.join(BASE_DIR, "tiktok_metrics.db")
SAST       = ZoneInfo("Africa/Johannesburg")
BROWSER    = "safari184"
HEADERS    = {"Accept-Language": "en-US,en;q=0.9"}
TIMEOUT    = 15
PAGE_DATA  = re.compile(
    r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">(.*?)</script>',
    re.S)

def ensure_campaign_tracking_schema(conn):
    """Add Stage B tracking columns without changing existing campaign data."""
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(campaigns_sync)")
    }
    additions = {
        "previous_total_comments_count": "INTEGER",
        "comment_count_change": "INTEGER NOT NULL DEFAULT 0",
        "scrape_status": "TEXT NOT NULL DEFAULT 'idle'",
        "last_scraped_public_count": "INTEGER",
        "scrape_error": "TEXT",
    }
    for name, declaration in additions.items():
        if name not in columns:
            conn.execute(
                f"ALTER TABLE campaigns_sync ADD COLUMN {name} {declaration}"
            )
    conn.commit()


def load_targets(conn):
    return list(conn.execute("""
        SELECT campaign_id, portal_id, name, url, total_comments_count
          FROM campaigns_sync
         WHERE removed_at IS NULL
         ORDER BY portal_id, url
    """))

def fetch_comment_count(session, url):
    """Returns (count, error_code). error_code is None on success.
    Distinguishes permanent (video gone) from transient (network, rate-limit)."""
    try:
        resp = session.get(url, headers=HEADERS, timeout=TIMEOUT)
        if resp.status_code == 404:
            return None, "VIDEO_UNAVAILABLE"
        if resp.status_code != 200:
            return None, f"HTTP_{resp.status_code}"
        m = PAGE_DATA.search(resp.text)
        if not m:
            # HTTP 200 but no hydration block — either rate-limited or video gone.
            # Heuristic: TikTok's "not available" page contains this phrase.
            if "video currently unavailable" in resp.text.lower() \
               or "couldn't find this video" in resp.text.lower() \
               or "this video is unavailable" in resp.text.lower():
                return None, "VIDEO_UNAVAILABLE"
            return None, "NO_HYDRATION_DATA"
        data = json.loads(m.group(1))
        item = (data.get("__DEFAULT_SCOPE__", {})
                    .get("webapp.video-detail", {})
                    .get("itemInfo", {})
                    .get("itemStruct", {}))
        if not item:
            return None, "VIDEO_UNAVAILABLE"
        stats = item.get("statsV2") or item.get("stats") or {}
        cc = stats.get("commentCount")
        return (int(cc), None) if cc is not None else (None, "COUNT_KEY_MISSING")
    except Exception as e:
        return None, type(e).__name__

def log_status_transition(conn, campaign_id, portal_id, prev_status, new_status, now):
    """Emit video_lost only after 3 consecutive fails (~30min of real down).
    Emit video_recovered only on transition out of a confirmed-lost state.
    Ignore single-run noise (TikTok rate-limits sporadically)."""
    STREAK = 3

    if prev_status == new_status:
        return

    if new_status == "fail":
        streak = 0
        for (s,) in conn.execute(
            "SELECT status FROM metrics_v2 WHERE campaign_id=? ORDER BY id DESC LIMIT ?",
            (campaign_id, STREAK)):
            if s != "fail":
                break
            streak += 1
        streak += 1   # include the fail we're about to write
        if streak < STREAK:
            return
        already = conn.execute("""
            SELECT 1 FROM campaign_changes
             WHERE campaign_id=? AND field='video_lost' AND emailed_at IS NULL
             LIMIT 1
        """, (campaign_id,)).fetchone()
        if already:
            return
        field = "video_lost"
    elif new_status == "ok":
        streak = 0
        for (s,) in conn.execute(
            "SELECT status FROM metrics_v2 WHERE campaign_id=? ORDER BY id DESC LIMIT ?",
            (campaign_id, STREAK)):
            if s != "fail":
                break
            streak += 1
        if streak < STREAK:
            return
        field = "video_recovered"
    else:
        return

    conn.execute("""
        INSERT INTO campaign_changes
          (campaign_id, portal_id, field, old_value, new_value, detected_at)
        VALUES (?,?,?,?,?,?)
    """, (campaign_id, portal_id, field, prev_status, new_status, now))

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0,
                    help="only scrape first N targets (0 = all)")
    ap.add_argument("--sleep-min", type=float, default=6.0)
    ap.add_argument("--sleep-max", type=float, default=15.0)
    ap.add_argument("--dry-run", action="store_true",
                    help="don't write to metrics_v2 or campaign counts, only print")
    ap.add_argument("--db", default=DB_FILE,
                    help="SQLite database path; use a copied database for testing")
    args = ap.parse_args()

    db_file = os.path.abspath(args.db)
    if not os.path.exists(db_file):
        sys.exit(f"FATAL: {db_file} missing")

    conn = sqlite3.connect(db_file)
    conn.row_factory = sqlite3.Row
    if not args.dry_run:
        ensure_campaign_tracking_schema(conn)
    targets = load_targets(conn)
    if args.limit:
        targets = targets[:args.limit]
    print(f"targets: {len(targets)}  dry_run={args.dry_run}")

    session = requests.Session(impersonate=BROWSER)
    ok = fail = 0
    for i, t in enumerate(targets, 1):
        cc, err = fetch_comment_count(session, t["url"])
        ts = datetime.now(SAST).isoformat()
        status = "ok" if cc is not None else "fail"
        if status == "ok": ok += 1
        else:              fail += 1
        print(f"[{i}/{len(targets)}] portal={t['portal_id']} name={t['name']!r} "
              f"-> {cc if cc is not None else err} ({status})")

        # look up previous status for this campaign before we insert
        prev = conn.execute(
            "SELECT status FROM metrics_v2 WHERE campaign_id=? ORDER BY id DESC LIMIT 1",
            (t["campaign_id"],)).fetchone()
        prev_status = prev["status"] if prev else None

        if not args.dry_run:
            log_status_transition(conn, t["campaign_id"], t["portal_id"],
                                  prev_status, status, ts)
            conn.execute("""
                INSERT INTO metrics_v2
                  (ts, url, status, comment_count, error, portal_id, campaign_id)
                VALUES (?,?,?,?,?,?,?)
            """, (ts, t["url"], status, cc, err, t["portal_id"], t["campaign_id"]))

            # Record the latest public-count transition. Only increases create
            # Stage B work; decreases are recorded but do not trigger a scrape.
            if cc is not None:
                old_count = t["total_comments_count"]
                if old_count is None:
                    conn.execute("""
                        UPDATE campaigns_sync
                           SET total_comments_count=?,
                               previous_total_comments_count=NULL,
                               comment_count_change=0,
                               scrape_status='idle'
                         WHERE campaign_id=?
                    """, (cc, t["campaign_id"]))
                    print(f"    SQLITE PUBLIC COUNT INITIALIZED: NULL -> {cc}")
                elif int(old_count) != cc:
                    delta = cc - int(old_count)
                    scrape_status = "pending" if delta > 0 else "not_required"
                    conn.execute("""
                        UPDATE campaigns_sync
                           SET previous_total_comments_count=?,
                               total_comments_count=?,
                               comment_count_change=?,
                               scrape_status=?,
                               scrape_error=NULL
                         WHERE campaign_id=?
                    """, (
                        int(old_count), cc, delta, scrape_status,
                        t["campaign_id"],
                    ))
                    print(
                        f"    SQLITE PUBLIC COUNT UPDATED: {old_count} -> {cc} "
                        f"(change={delta:+d}, scrape_status={scrape_status})"
                    )

            conn.commit()

        if i < len(targets):
            time.sleep(random.uniform(args.sleep_min, args.sleep_max))

    print(f"\ndone: ok={ok} fail={fail} wrote={0 if args.dry_run else ok+fail} rows")
    conn.close()

if __name__ == "__main__":
    main()

# --- helper added in Step 7 (used by main below via monkeypatch) ---
def _fail_streak(conn, campaign_id, cap=10):
    n = 0
    for (s,) in conn.execute(
        "SELECT status FROM metrics_v2 WHERE campaign_id=? ORDER BY id DESC LIMIT ?",
        (campaign_id, cap)):
        if s != "fail":
            break
        n += 1
    return n
