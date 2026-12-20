#!/usr/bin/env python3
"""Scrape public TikTok engagement metrics into the Stage A SQLite database.

Reads active campaign targets from campaigns_sync and records each observation
in metrics_v2. Comment-count change detection remains the Stage B trigger.
"""
import os
import re
import sys
import json
import time
import random
import sqlite3
import argparse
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


def require_schema(conn):
    """Validate the migrated Stage A metrics schema without runtime DDL."""
    campaign_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(campaigns_sync)")
    }
    required_campaign = {
        "campaign_id", "portal_id", "name", "url", "status", "deleted_at",
        "removed_at", "total_comments_count", "previous_total_comments_count",
        "comment_count_change", "scrape_status", "last_scraped_public_count",
        "scrape_error", "total_likes_count", "total_shared_count",
        "total_saved_count",
    }
    missing = sorted(required_campaign - campaign_columns)
    if missing:
        raise RuntimeError(
            "campaigns_sync schema is incomplete: " + ", ".join(missing)
            + ". Run stage_a_comment_count/migrate_sqlite.py first."
        )
    metrics_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(metrics_v2)")
    }
    required_metrics = {
        "ts", "url", "status", "comment_count", "error", "portal_id",
        "campaign_id", "like_count", "shared_count", "saved_count",
    }
    missing = sorted(required_metrics - metrics_columns)
    if missing:
        raise RuntimeError(
            "metrics_v2 schema is incomplete: " + ", ".join(missing)
            + ". Run stage_a_comment_count/migrate_sqlite.py first."
        )


def load_targets(conn):
    """Return active, non-removed campaigns only."""
    return list(conn.execute("""
        SELECT campaign_id, portal_id, name, url, total_comments_count
          FROM campaigns_sync
         WHERE status = 'active'
           AND removed_at IS NULL
           AND deleted_at IS NULL
         ORDER BY portal_id, url
    """))


def _parse_nonnegative_count(value):
    """Convert a TikTok count to int; return None when absent or invalid."""
    if value is None:
        return None
    try:
        count = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return count if count >= 0 else None


def _read_stat(stats_v2, stats, key):
    """Prefer statsV2, falling back to stats when its value is unavailable."""
    for source in (stats_v2, stats):
        if isinstance(source, dict):
            value = _parse_nonnegative_count(source.get(key))
            if value is not None:
                return value
    return None


def classify_comment_count_change(previous_count, current_count):
    """Return (previous, delta, scrape_status) for Stage B scheduling."""
    if previous_count is None:
        return None, 0, "idle"
    previous = int(previous_count)
    delta = int(current_count) - previous
    if delta == 0:
        return previous, 0, "unchanged"
    return previous, delta, "pending" if delta > 0 else "not_required"


def fetch_public_metrics(session, url):
    """Return (metrics, error_code); comments are required for a successful scrape.

    Likes, shares and saves are optional because TikTok may omit individual
    engagement fields. Missing optional values remain None and do not erase
    previously stored campaign totals.
    """
    try:
        resp = session.get(url, headers=HEADERS, timeout=TIMEOUT)
        if resp.status_code == 404:
            return None, "VIDEO_UNAVAILABLE"
        if resp.status_code != 200:
            return None, f"HTTP_{resp.status_code}"

        match = PAGE_DATA.search(resp.text)
        if not match:
            page = resp.text.lower()
            if (
                "video currently unavailable" in page
                or "couldn't find this video" in page
                or "this video is unavailable" in page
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

        stats_v2 = item.get("statsV2")
        stats = item.get("stats")

        metrics = {
            "comment_count": _read_stat(stats_v2, stats, "commentCount"),
            "like_count": _read_stat(stats_v2, stats, "diggCount"),
            "share_count": _read_stat(stats_v2, stats, "shareCount"),
            "save_count": _read_stat(stats_v2, stats, "collectCount"),
        }

        if metrics["comment_count"] is None:
            return None, "COMMENT_COUNT_MISSING_OR_INVALID"

        return metrics, None

    except Exception as exc:
        return None, type(exc).__name__


def log_status_transition(conn, campaign_id, portal_id, prev_status, new_status, now):
    """Record one loss alert after 3 failures and one recovery after that outage."""
    streak_limit = 3
    recent_statuses = [
        row[0] for row in conn.execute(
            "SELECT status FROM metrics_v2 WHERE campaign_id=? ORDER BY id DESC LIMIT ?",
            (campaign_id, streak_limit),
        )
    ]

    unresolved_loss = conn.execute("""
        SELECT 1
          FROM campaign_changes AS lost
         WHERE lost.campaign_id = ?
           AND lost.field = 'video_lost'
           AND NOT EXISTS (
               SELECT 1
                 FROM campaign_changes AS recovered
                WHERE recovered.campaign_id = lost.campaign_id
                  AND recovered.field = 'video_recovered'
                  AND recovered.id > lost.id
           )
         ORDER BY lost.id DESC
         LIMIT 1
    """, (campaign_id,)).fetchone()

    if new_status == "fail":
        # Include the failure about to be inserted. Do not short-circuit when
        # prev_status is also fail: that is exactly how a streak is formed.
        failure_streak = 1
        for status in recent_statuses:
            if status != "fail":
                break
            failure_streak += 1
        if failure_streak < streak_limit or unresolved_loss:
            return
        field = "video_lost"

    elif new_status == "ok":
        # A recovery is meaningful only after a confirmed, unresolved outage.
        if len(recent_statuses) < streak_limit:
            return
        if any(status != "fail" for status in recent_statuses):
            return
        if not unresolved_loss:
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
    parser.add_argument(
        "--limit", type=int, default=0,
        help="only scrape first N targets (0 = all)",
    )
    parser.add_argument("--sleep-min", type=float, default=6.0)
    parser.add_argument("--sleep-max", type=float, default=15.0)
    parser.add_argument(
        "--dry-run", action="store_true",
        help="do not write to metrics_v2 or campaign counts; only print",
    )
    parser.add_argument(
        "--db", default=DB_FILE,
        help="SQLite database path; use a copied database for testing",
    )
    args = parser.parse_args()

    if args.limit < 0:
        parser.error("--limit cannot be negative")
    if args.sleep_min < 0 or args.sleep_max < args.sleep_min:
        parser.error("sleep values must satisfy 0 <= sleep-min <= sleep-max")

    db_file = os.path.abspath(args.db)
    if not os.path.exists(db_file):
        sys.exit(f"FATAL: {db_file} missing")

    conn = sqlite3.connect(db_file)
    conn.row_factory = sqlite3.Row

    session = None
    try:
        require_schema(conn)
        targets = load_targets(conn)
        if args.limit:
            targets = targets[:args.limit]

        print(f"targets: {len(targets)}  dry_run={args.dry_run}")
        session = requests.Session(impersonate=BROWSER)
        ok = fail = 0

        for index, target in enumerate(targets, 1):
            metrics, error = fetch_public_metrics(session, target["url"])
            timestamp = datetime.now(SAST).isoformat()
            comment_count = metrics["comment_count"] if metrics else None
            status = "ok" if comment_count is not None else "fail"

            if status == "ok":
                ok += 1
            else:
                fail += 1

            if metrics:
                print(
                    f"[{index}/{len(targets)}] portal={target['portal_id']} "
                    f"name={target['name']!r} -> comments={metrics['comment_count']} "
                    f"likes={metrics['like_count']} shares={metrics['share_count']} "
                    f"saves={metrics['save_count']} ({status})"
                )
            else:
                print(
                    f"[{index}/{len(targets)}] portal={target['portal_id']} "
                    f"name={target['name']!r} -> {error} ({status})"
                )

            previous = conn.execute(
                "SELECT status FROM metrics_v2 WHERE campaign_id=? ORDER BY id DESC LIMIT 1",
                (target["campaign_id"],),
            ).fetchone()
            previous_status = previous["status"] if previous else None

            if not args.dry_run:
                log_status_transition(
                    conn, target["campaign_id"], target["portal_id"],
                    previous_status, status, timestamp,
                )

                conn.execute("""
                    INSERT INTO metrics_v2
                      (ts, url, status, comment_count, error, portal_id,
                       campaign_id, like_count, shared_count, saved_count)
                    VALUES (?,?,?,?,?,?,?,?,?,?)
                """, (
                    timestamp,
                    target["url"],
                    status,
                    comment_count,
                    error,
                    target["portal_id"],
                    target["campaign_id"],
                    metrics["like_count"] if metrics else None,
                    metrics["share_count"] if metrics else None,
                    metrics["save_count"] if metrics else None,
                ))

                if metrics:
                    # Update each optional metric only when its supplied value
                    # differs from the stored value. Missing values are ignored.
                    current_engagement = conn.execute("""
                        SELECT total_likes_count, total_shared_count,
                               total_saved_count
                          FROM campaigns_sync
                         WHERE campaign_id = ?
                    """, (target["campaign_id"],)).fetchone()

                    changed_fields = []
                    changed_values = []
                    metric_columns = (
                        ("like_count", "total_likes_count"),
                        ("share_count", "total_shared_count"),
                        ("save_count", "total_saved_count"),
                    )
                    for metric_key, column_name in metric_columns:
                        new_value = metrics[metric_key]
                        old_value = current_engagement[column_name]
                        if new_value is not None and new_value != old_value:
                            changed_fields.append(f"{column_name} = ?")
                            changed_values.append(new_value)

                    if changed_fields:
                        conn.execute(
                            "UPDATE campaigns_sync SET "
                            + ", ".join(changed_fields)
                            + " WHERE campaign_id = ?",
                            (*changed_values, target["campaign_id"]),
                        )
                        print(
                            "    SQLITE ENGAGEMENT UPDATED: "
                            + ", ".join(
                                f"{column_name}={metrics[metric_key]}"
                                for metric_key, column_name in metric_columns
                                if metrics[metric_key] is not None
                                and metrics[metric_key] != current_engagement[column_name]
                            )
                        )

                    # Only comment-count increases create Stage B work.
                    old_count = target["total_comments_count"]
                    previous_count, delta, scrape_status = classify_comment_count_change(
                        old_count, comment_count
                    )
                    if previous_count is None:
                        conn.execute("""
                            UPDATE campaigns_sync
                               SET total_comments_count=?,
                                   previous_total_comments_count=NULL,
                                   comment_count_change=0,
                                   scrape_status='idle'
                             WHERE campaign_id=?
                        """, (comment_count, target["campaign_id"]))
                        print(
                            f"    SQLITE PUBLIC COUNT INITIALIZED: "
                            f"NULL -> {comment_count}"
                        )
                    elif scrape_status != "unchanged":
                        conn.execute("""
                            UPDATE campaigns_sync
                               SET previous_total_comments_count=?,
                                   total_comments_count=?,
                                   comment_count_change=?,
                                   scrape_status=?,
                                   scrape_error=NULL
                             WHERE campaign_id=?
                        """, (
                            int(old_count), comment_count, delta,
                            scrape_status, target["campaign_id"],
                        ))
                        print(
                            f"    SQLITE PUBLIC COUNT UPDATED: {old_count} -> "
                            f"{comment_count} (change={delta:+d}, "
                            f"scrape_status={scrape_status})"
                        )

                conn.commit()

            if index < len(targets):
                time.sleep(random.uniform(args.sleep_min, args.sleep_max))

        print(
            f"\ndone: ok={ok} fail={fail} "
            f"wrote={0 if args.dry_run else ok + fail} rows"
        )

    finally:
        if session is not None:
            session.close()
        conn.close()


if __name__ == "__main__":
    main()
