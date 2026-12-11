#!/usr/bin/env python3
"""Synchronize campaign JSON placeholders under Content/Portal_ID/.

Stage A owns campaign folder/file lifecycle.
Stage B writes the scrape JSON into the exact campaign-name file created here.
Non-empty JSON files are preserved when a campaign is removed.
"""
import argparse
import fcntl
import sqlite3
import sys
from pathlib import Path

BASE_DIR = Path("/home/pi/hubspot_tiktok/stage_a_comment_count")
DB_FILE = BASE_DIR / "tiktok_metrics.db"
LOCK_FILE = BASE_DIR / "sync.lock"
CONTENT_DIR = Path("/home/pi/hubspot_tiktok/Content")
STATE_TABLE = "content_sync_state_v2"


def fail(message):
    raise RuntimeError(message)


def safe_component(value, label):
    # Keep the database value unchanged so the filename matches the campaign
    # name exactly. Reject only values that cannot safely form one path part.
    value = str(value if value is not None else "")
    if not value or value in (".", ".."):
        fail(f"Invalid {label}: {value!r}")
    if any(char in value for char in ("/", "\\", "\x00")):
        fail(f"Unsafe {label}: {value!r}")
    return value


def load_campaigns(conn):
    rows = conn.execute("""
        SELECT campaign_id, portal_id, name
        FROM campaigns_sync
        WHERE lower(trim(COALESCE(status, ''))) = 'active'
          AND deleted_at IS NULL
          AND removed_at IS NULL
        ORDER BY portal_id, name, campaign_id
    """).fetchall()

    campaigns = {}
    target_paths = {}
    for row in rows:
        campaign_id = str(row["campaign_id"])
        portal_id = safe_component(row["portal_id"], "portal_id")
        name = safe_component(row["name"], "campaign name")
        relative_path = f"{portal_id}/{name}.json"
        if relative_path in target_paths:
            fail(
                "Two active campaigns resolve to the same JSON filename: "
                f"{relative_path!r} (campaigns {target_paths[relative_path]} "
                f"and {campaign_id}). Campaign names must be unique per portal."
            )
        target_paths[relative_path] = campaign_id
        campaigns[campaign_id] = {
            "portal_id": portal_id,
            "name": name,
            "relative_path": relative_path,
        }
    return campaigns


def load_state(conn):
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (STATE_TABLE,),
    ).fetchone()
    if not exists:
        return {}
    rows = conn.execute(
        f"SELECT campaign_id, portal_id, name, relative_path FROM {STATE_TABLE}"
    ).fetchall()
    return {
        str(row["campaign_id"]): {
            "portal_id": row["portal_id"],
            "name": row["name"],
            "relative_path": row["relative_path"],
        }
        for row in rows
    }


def inspect_content_root():
    if not CONTENT_DIR.exists():
        return
    if CONTENT_DIR.is_symlink() or not CONTENT_DIR.is_dir():
        fail(f"Content path is not a safe directory: {CONTENT_DIR}")
    for path in CONTENT_DIR.iterdir():
        if path.is_symlink():
            fail(f"Symlink found in Content directory: {path}")
        if not path.is_dir():
            fail(f"Unexpected file directly inside Content root: {path}")


def plan_changes(campaigns, previous_state):
    actions = []
    active_ids = set(campaigns)

    # Removed campaigns: remove only an empty placeholder. Keep real scrape data.
    for campaign_id, previous in previous_state.items():
        if campaign_id in active_ids:
            continue
        old_path = CONTENT_DIR / previous["relative_path"]
        if old_path.exists() and old_path.is_file() and old_path.stat().st_size == 0:
            actions.append(("REMOVE_EMPTY", campaign_id, old_path, None))
        elif old_path.exists():
            actions.append(("KEEP_HISTORY", campaign_id, old_path, None))
        else:
            actions.append(("REMOVE_STATE", campaign_id, old_path, None))

    # Active campaigns: create placeholders, or rename the existing file on edits.
    for campaign_id, current in campaigns.items():
        target = CONTENT_DIR / current["relative_path"]
        previous = previous_state.get(campaign_id)
        source = CONTENT_DIR / previous["relative_path"] if previous else None

        if previous and source != target and source.exists():
            if target.exists():
                fail(
                    f"Cannot rename {source} to {target}: destination already exists. "
                    "No files have been changed."
                )
            actions.append(("RENAME", campaign_id, source, target))
        elif not target.exists():
            actions.append(("CREATE_EMPTY", campaign_id, target, None))
        else:
            if not target.is_file() or target.is_symlink():
                fail(f"Campaign JSON path is not a regular file: {target}")
            actions.append(("KEEP_FILE", campaign_id, target, None))

    return actions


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
            inspect_content_root()
            campaigns = load_campaigns(conn)
            previous_state = load_state(conn)
            actions = plan_changes(campaigns, previous_state)

            counts = {}
            print("\\n===== CONTENT CAMPAIGN FILE SYNC =====")
            print(f"Active campaigns: {len(campaigns)}")
            print(f"Mode: {'APPLY' if apply_changes else 'DRY RUN'}")
            for action, campaign_id, source, target in actions:
                counts[action] = counts.get(action, 0) + 1
                if action == "RENAME":
                    print(f"RENAME  {source} -> {target}")
                elif action == "CREATE_EMPTY":
                    print(f"CREATE  {source} (empty JSON placeholder)")
                elif action == "REMOVE_EMPTY":
                    print(f"REMOVE  {source} (empty placeholder; campaign removed)")
                elif action == "KEEP_HISTORY":
                    print(f"KEEP    {source} (non-empty scrape data)")
                elif action == "KEEP_FILE":
                    print(f"KEEP    {source}")
            for key in ("CREATE_EMPTY", "RENAME", "REMOVE_EMPTY", "KEEP_HISTORY", "KEEP_FILE"):
                print(f"{key}: {counts.get(key, 0)}")

            if not apply_changes:
                print("\\nDRY RUN ONLY — no folders, files, or SQLite state changed.")
                return

            CONTENT_DIR.mkdir(parents=True, exist_ok=True)
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS {STATE_TABLE} (
                    campaign_id TEXT PRIMARY KEY,
                    portal_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    relative_path TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Apply planned filesystem operations.
            for action, campaign_id, source, target in actions:
                if action == "RENAME":
                    target.parent.mkdir(parents=True, exist_ok=True)
                    source.rename(target)
                elif action == "CREATE_EMPTY":
                    source.parent.mkdir(parents=True, exist_ok=True)
                    # Exclusive creation prevents accidental truncation.
                    with source.open("x", encoding="utf-8"):
                        pass
                elif action == "REMOVE_EMPTY":
                    try:
                        source.unlink()
                    except FileNotFoundError:
                        pass

            # Refresh state for active campaigns; forget removed campaign mappings.
            for campaign_id, current in campaigns.items():
                conn.execute(f"""
                    INSERT INTO {STATE_TABLE}
                        (campaign_id, portal_id, name, relative_path, updated_at)
                    VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(campaign_id) DO UPDATE SET
                        portal_id=excluded.portal_id,
                        name=excluded.name,
                        relative_path=excluded.relative_path,
                        updated_at=CURRENT_TIMESTAMP
                """, (
                    campaign_id,
                    current["portal_id"],
                    current["name"],
                    current["relative_path"],
                ))
            for campaign_id in previous_state:
                if campaign_id not in campaigns:
                    conn.execute(
                        f"DELETE FROM {STATE_TABLE} WHERE campaign_id=?",
                        (campaign_id,),
                    )

            conn.commit()
            print("\\nCampaign folder/file synchronization completed.")
            print(f"Content root: {CONTENT_DIR}")
            print("Campaign JSON files were not overwritten.")
        finally:
            conn.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply folder/file changes. Without this flag, only show a dry run.",
    )
    args = parser.parse_args()
    try:
        sync(args.apply)
    except Exception as exc:
        print(f"\\n[FATAL] {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
