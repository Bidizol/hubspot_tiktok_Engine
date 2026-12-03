#!/usr/bin/env python3

import argparse
import fcntl
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path("/home/pi/hubspot_tiktok/stage_a_comment_count")
DB_FILE = BASE_DIR / "tiktok_metrics.db"
LOCK_FILE = BASE_DIR / "sync.lock"
CONTENT_DIR = Path("/home/pi/hubspot_tiktok/stage_cd_ingest/Content")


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
        ORDER BY portal_id, name
    """).fetchall()

    campaigns = {}
    targets = {}

    for row in rows:
        cid = str(row["campaign_id"])
        portal = safe_component(row["portal_id"], "portal_id")
        name = safe_component(row["name"], "campaign name")

        relative_path = f"{portal}/{name}.txt"

        if relative_path in targets:
            fail(
                f"Duplicate campaign filename: {relative_path}\n"
                f"Campaign IDs: {targets[relative_path]} and {cid}"
            )

        targets[relative_path] = cid
        campaigns[cid] = {
            "portal_id": portal,
            "name": name,
            "relative_path": relative_path,
        }

    return campaigns


def load_state(conn):
    exists = conn.execute("""
        SELECT 1 FROM sqlite_master
        WHERE type='table' AND name='content_sync_state'
    """).fetchone()

    if not exists:
        return {}

    return {
        row["campaign_id"]: row["relative_path"]
        for row in conn.execute("""
            SELECT campaign_id, relative_path
            FROM content_sync_state
        """)
    }


def list_content_files():
    files = set()

    if not CONTENT_DIR.exists():
        return files

    for portal_dir in CONTENT_DIR.iterdir():
        if portal_dir.is_symlink():
            fail(f"Symlink found in Content directory: {portal_dir}")

        if not portal_dir.is_dir():
            continue

        for path in portal_dir.rglob("*"):
            if path.is_symlink():
                fail(f"Symlink found in Content directory: {path}")

            if path.is_file():
                files.add(path.relative_to(CONTENT_DIR).as_posix())

    return files


def sync(apply_changes):
    if not DB_FILE.exists():
        fail(f"SQLite database not found: {DB_FILE}")

    if not CONTENT_DIR.exists() and apply_changes:
        CONTENT_DIR.mkdir(parents=True)

    if not CONTENT_DIR.exists():
        print(f"Content directory does not exist yet: {CONTENT_DIR}")
        return

    # Use the same lock as sync_campaigns.py.
    # This prevents reading SQLite while another campaign sync is running.
    with open(LOCK_FILE, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fail("Another campaign synchronization is running. Aborting.")

        conn = sqlite3.connect(DB_FILE)
        conn.row_factory = sqlite3.Row

        try:
            campaigns = load_campaigns(conn)
            old_state = load_state(conn)
            existing_files = list_content_files()

            desired_files = {
                item["relative_path"] for item in campaigns.values()
            }

            predicted_files = set(existing_files)
            actions = []

            # Plan creates and renames.
            for cid, campaign in campaigns.items():
                target = campaign["relative_path"]
                old = old_state.get(cid)

                if old and old != target:
                    if old in predicted_files:
                        if target in predicted_files:
                            fail(
                                f"Rename conflict for campaign {cid}: "
                                f"both {old!r} and {target!r} exist."
                            )

                        actions.append(("RENAME", old, target))
                        predicted_files.remove(old)
                        predicted_files.add(target)

                    elif target not in predicted_files:
                        actions.append(("CREATE", target, None))
                        predicted_files.add(target)

                elif target not in predicted_files:
                    actions.append(("CREATE", target, None))
                    predicted_files.add(target)

            # Plan removal of campaigns no longer active.
            for cid, old in old_state.items():
                if cid not in campaigns and old in predicted_files:
                    actions.append(("DELETE", old, None))
                    predicted_files.remove(old)

            # Remove legacy or unmanaged files from portal directories.
            # The Content directory is dedicated to campaign files.
            for relative_path in sorted(predicted_files - desired_files):
                actions.append(("PRUNE", relative_path, None))

            print("\n===== CONTENT DIRECTORY SYNC =====")
            print(f"Active campaigns: {len(campaigns)}")
            print(f"Existing files:   {len(existing_files)}")
            print(f"Planned actions:  {len(actions)}")
            print(f"Mode:             {'APPLY' if apply_changes else 'DRY RUN'}")
            print()

            if not actions:
                print("Already synchronized. No changes required.")

            for action, source, target in actions:
                if action == "RENAME":
                    print(f"RENAME  {source} -> {target}")
                else:
                    print(f"{action:<8} {source}")

            if not apply_changes:
                print("\nDRY RUN ONLY — no files or database records changed.")
                return

            # Execute planned filesystem operations.
            for action, source, target in actions:
                source_path = CONTENT_DIR / source

                if action == "RENAME":
                    target_path = CONTENT_DIR / target
                    target_path.parent.mkdir(parents=True, exist_ok=True)

                    if target_path.exists():
                        fail(f"Rename destination appeared unexpectedly: {target_path}")

                    if source_path.exists():
                        source_path.rename(target_path)
                    else:
                        fail(f"Rename source disappeared: {source_path}")

                elif action == "CREATE":
                    source_path.parent.mkdir(parents=True, exist_ok=True)

                    # Exclusive creation prevents accidental overwriting.
                    with source_path.open("x", encoding="utf-8"):
                        pass

                elif action in ("DELETE", "PRUNE"):
                    if source_path.is_file():
                        source_path.unlink()

            # Remove empty directories, including obsolete portal folders.
            for directory, subdirs, filenames in os.walk(
                CONTENT_DIR, topdown=False
            ):
                path = Path(directory)

                if path == CONTENT_DIR:
                    continue

                try:
                    path.rmdir()
                except OSError:
                    pass

            # Save the new filesystem-to-campaign mapping.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS content_sync_state (
                    campaign_id TEXT PRIMARY KEY,
                    portal_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    relative_path TEXT NOT NULL,
                    synced_at TEXT NOT NULL
                )
            """)

            now = datetime.now(timezone.utc).isoformat()

            conn.execute("DELETE FROM content_sync_state")

            conn.executemany("""
                INSERT INTO content_sync_state
                    (campaign_id, portal_id, name, relative_path, synced_at)
                VALUES (?, ?, ?, ?, ?)
            """, [
                (
                    cid,
                    campaign["portal_id"],
                    campaign["name"],
                    campaign["relative_path"],
                    now,
                )
                for cid, campaign in campaigns.items()
            ])

            conn.commit()

            print("\nFilesystem synchronization completed.")
            print(f"Campaign files synchronized: {len(campaigns)}")

        finally:
            conn.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply changes. Without this flag, only show a dry run.",
    )
    args = parser.parse_args()

    try:
        sync(args.apply)
    except Exception as exc:
        print(f"\n[FATAL] {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
