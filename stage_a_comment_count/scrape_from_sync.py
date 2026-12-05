#!/usr/bin/env python3
"""Stage A public-count monitor. Reads campaigns_sync and records observations in metrics_v2."""
import os, re, sys, json, time, random, sqlite3, argparse
from datetime import datetime
from zoneinfo import ZoneInfo
from curl_cffi import requests

BASE_DIR = "/home/pi/hubspot_tiktok/stage_a_comment_count"
DB_FILE = os.path.join(BASE_DIR, "tiktok_metrics.db")
SAST = ZoneInfo("Africa/Johannesburg")
BROWSER = "safari184"
HEADERS = {"Accept-Language": "en-US,en;q=0.9"}
TIMEOUT = 15
PAGE_DATA = re.compile(
    r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">(.*?)</script>',
    re.S,
)


def load_targets(conn):
    return list(conn.execute("""
        SELECT campaign_id, portal_id, name, url
          FROM campaigns_sync
         WHERE removed_at IS NULL
         ORDER BY portal_id, url
    """))


def fetch_comment_count(session, url):
    """Returns (count, error_code). A failure never returns a fake count."""
    try:
        resp = session.get(url, headers=HEADERS, timeout=TIMEOUT)
        if resp.status_code == 404:
            return None, "VIDEO_UNAVAILABLE"
        if resp.status_code != 200:
            return None, f"HTTP_{resp.status_code}"
        match = PAGE_DATA.search(resp.text)
        if not match:
            body = resp.text.lower()
            if (
                "video currently unavailable" in body
                or "couldn't find this video" in body
                or "this video is unavailable" in body
            ):
                return None, "VIDEO_UNAVAILABLE"
            return None, "NO_HYDRATION_DATA"
        data = json.loads(match.group(1))
        item = (
            data.get("__DEFAULT_SCOPE__", {})
            .get("webapp.video-detail", {})
            .get("itemInfo", {})
            .get("itemStruct", {})
        )
        if not item:
            return None, "VIDEO_UNAVAILABLE"
        stats = item.get("statsV2") or item.get("stats") or {}
        count = stats.get("commentCount")
        return (int(count), None) if count is not None else (None, "COUNT_KEY_MISSING")
    except Exception as exc:
        return None, type(exc).__name__


def log_status_transition(conn, campaign_id, portal_id, prev_status, new_status, now):
    """Original Stage A availability alert behavior: three fails to lose, three to recover."""
    streak_limit = 3
    if prev_status == new_status:
        return

    if new_status == "fail":
        streak = 0
        for (status,) in conn.execute(
            "SELECT status FROM metrics_v2 WHERE campaign_id=? ORDER BY id DESC LIMIT ?",
            (campaign_id, streak_limit),
        ):
            if status != "fail":
                break
            streak += 1
        streak += 1
        if streak < streak_limit:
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
        for (status,) in conn.execute(
            "SELECT status FROM metrics_v2 WHERE campaign_id=? ORDER BY id DESC LIMIT ?",
            (campaign_id, streak_limit),
        ):
            if status != "fail":
                break
            streak += 1
        if streak < streak_limit:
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
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=0,
                        help="only scrape first N targets (0 = all)")
    parser.add_argument("--sleep-min", type=float, default=6.0)
    parser.add_argument("--sleep-max", type=float, default=15.0)
    parser.add_argument("--dry-run", action="store_true",
                        help="do not write to SQLite")
    args = parser.parse_args()

    if not os.path.exists(DB_FILE):
        sys.exit(f"FATAL: {DB_FILE} missing")

    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    targets = load_targets(conn)
    if args.limit:
        targets = targets[:args.limit]
    print(f"targets: {len(targets)} dry_run={args.dry_run}")

    session = requests.Session(impersonate=BROWSER)
    ok = fail = changed = 0
    for index, target in enumerate(targets, 1):
        count, error = fetch_comment_count(session, target["url"])
        checked_at = datetime.now(SAST).isoformat()
        status = "ok" if count is not None else "fail"
        if status == "ok":
            ok += 1
        else:
            fail += 1
        print(
            f"[{index}/{len(targets)}] portal={target['portal_id']} "
            f"name={target['name']!r} -> {count if count is not None else error} ({status})"
        )

        previous = conn.execute(
            "SELECT status FROM metrics_v2 WHERE campaign_id=? ORDER BY id DESC LIMIT 1",
            (target["campaign_id"],),
        ).fetchone()
        previous_status = previous["status"] if previous else None

        if not args.dry_run:
            log_status_transition(
                conn, target["campaign_id"], target["portal_id"],
                previous_status, status, checked_at
            )
            conn.execute("""
                INSERT INTO metrics_v2
                  (ts,url,status,comment_count,error,portal_id,campaign_id)
                VALUES (?,?,?,?,?,?,?)
            """, (
                checked_at, target["url"], status, count, error,
                target["portal_id"], target["campaign_id"]
            ))

            if count is not None:
                current = conn.execute("""
                    SELECT total_comments_count
                      FROM campaigns_sync
                     WHERE campaign_id=?
                """, (target["campaign_id"],)).fetchone()
                if current is None:
                    raise RuntimeError(
                        f"Campaign disappeared from SQLite mirror: {target['campaign_id']}"
                    )

                old_count = int(current["total_comments_count"] or 0)
                if count != old_count:
                    delta = count - old_count
                    conn.execute("""
                        UPDATE campaigns_sync
                           SET last_comment_count=?,
                               total_comments_count=?,
                               change_detected=1,
                               count_sync_pending=1,
                               last_count_checked_at=?,
                               count_state_initialized=1
                         WHERE campaign_id=?
                    """, (old_count, count, checked_at, target["campaign_id"]))
                    changed += 1
                    print(
                        f"    PUBLIC COUNT CHANGE: {old_count} -> {count} ({delta:+d})"
                    )
                else:
                    conn.execute("""
                        UPDATE campaigns_sync
                           SET last_count_checked_at=?, count_state_initialized=1
                         WHERE campaign_id=?
                    """, (checked_at, target["campaign_id"]))

            conn.commit()

        if index < len(targets):
            time.sleep(random.uniform(args.sleep_min, args.sleep_max))

    print(
        f"\ndone: ok={ok} fail={fail} changed={changed} "
        f"wrote={0 if args.dry_run else ok + fail} metric rows"
    )
    conn.close()


if __name__ == "__main__":
    main()
