#!/usr/bin/env python3
"""Ensure local portal folders exist for active TikTok campaigns.

Stage A owns campaign lifecycle and portal-folder creation only.
Stage B owns numbered JSON scrape files inside each portal folder.
This script never creates, renames, or deletes campaign data files.
"""
import argparse
import fcntl
import os
import sqlite3
import sys
from pathlib import Path

BASE_DIR = Path("/home/pi/hubspot_tiktok/stage_a_comment_count")
DB_FILE = BASE_DIR / "tiktok_metrics.db"
LOCK_FILE = BASE_DIR / "sync.lock"
CONTENT_DIR = Path("/home/pi/hubspot_tiktok/Content")


def fail(message):
    raise RuntimeError(message)


def safe_component(value, label):
    value = str(value or "").strip()
    if not value or value in (".", ".."):
        fail(f"Invalid {label}: {value!r}")
    if "/" in value or "\\" in value or "\x00" in value:
        fail(f"Unsafe {label}: {value!r}")
    return value


def load_campaigns(conn):
    rows = conn.execute("""
        SELECT campaign_id, portal_id, name
        FROM campaigns_sync
        WHERE removed_at IS NULL
          AND deleted_at IS NULL
          AND lower(COALESCE(status, '')) = 'active'
        ORDER BY portal_id, name
    """).fetchall()

    campaigns = {}
    portals = set()
    for row in rows:
        cid = str(row["campaign_id"])
        portal = safe_component(row["portal_id"], "portal_id")
        name = safe_component(row["name"], "campaign name")
        campaigns[cid] = {"portal_id": portal, "name": name}
        portals.add(portal)

    return campaigns, portals


def inspect_portal_directories():
    existing = set()
    if not CONTENT_DIR.exists():
        return existing
    if CONTENT_DIR.is_symlink() or not CONTENT_DIR.is_dir():
        fail(f"Content path is not a safe directory: {CONTENT_DIR}")

    for path in CONTENT_DIR.iterdir():
        if path.is_symlink():
            fail(f"Symlink found in Content directory: {path}")
        if path.is_dir():
            existing.add(path.name)
        elif path.is_file():
            fail(f"Unexpected file directly inside Content root: {path}")
    return existing


def sync(apply_changes):
    if not DB_FILE.exists():
        fail(f"SQLite database not found: {DB_FILE}")

    with open(LOCK_FILE, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fail("Another campaign synchronization is running. Aborting.")

        conn = sqlite3.connect(DB_FILE)
        conn.row_factory = sqlite3.Row
        try:
            campaigns, desired_portals = load_campaigns(conn)
            existing_portals = inspect_portal_directories()
            to_create = sorted(desired_portals - existing_portals)
            no_longer_active = sorted(existing_portals - desired_portals)

            # A portal folder is removable only when it is empty. Any JSON
            # scrape history is retained, even after a campaign is deleted.
            empty_obsolete = []
            retained_obsolete = []
            for portal in no_longer_active:
                path = CONTENT_DIR / portal
                if not any(path.iterdir()):
                    empty_obsolete.append(portal)
                else:
                    retained_obsolete.append(portal)

            print("\n===== CONTENT PORTAL FOLDER SYNC =====")
            print(f"Active campaigns:       {len(campaigns)}")
            print(f"Required portal folders:{len(desired_portals):>8}")
            print(f"Folders to create:      {len(to_create):>8}")
            print(f"Empty folders to remove:{len(empty_obsolete):>8}")
            print(f"Historical folders kept:{len(retained_obsolete):>8}")
            print(f"Mode:                   {'APPLY' if apply_changes else 'DRY RUN'}")
            for portal in to_create:
                print(f"CREATE  {portal}/")
            for portal in empty_obsolete:
                print(f"RMDIR   {portal}/ (empty)")
            for portal in retained_obsolete:
                print(f"KEEP    {portal}/ (contains existing data)")

            if not apply_changes:
                print("\nDRY RUN ONLY — no folders or files changed.")
                return

            CONTENT_DIR.mkdir(parents=True, exist_ok=True)
            for portal in to_create:
                (CONTENT_DIR / portal).mkdir(parents=True, exist_ok=True)

            for portal in empty_obsolete:
                path = CONTENT_DIR / portal
                try:
                    path.rmdir()
                except FileNotFoundError:
                    pass
                except OSError:
                    # A file may have appeared since planning; preserve it.
                    print(f"KEEP    {portal}/ (no longer empty)")

            print("\nPortal folder synchronization completed.")
            print(f"Content root: {CONTENT_DIR}")
            print(f"Active campaigns mapped to portal folders: {len(campaigns)}")
            print("Campaign data files were not modified.")
        finally:
            conn.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply folder changes. Without this flag, only show a dry run.",
    )
    args = parser.parse_args()
    try:
        sync(args.apply)
    except Exception as exc:
        print(f"\n[FATAL] {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
