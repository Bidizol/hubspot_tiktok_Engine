#!/usr/bin/env bash

# STAGE A: Campaign synchronization and public comment-count monitoring.
# Directory: /home/pi/hubspot_tiktok/stage_a_comment_count

set -Eeuo pipefail

STAGE_A_DIR="/home/pi/hubspot_tiktok/stage_a_comment_count"
PYTHON="/home/pi/hubspot_tiktok/venv/bin/python3"
LOG_DIR="/home/pi/hubspot_tiktok/logs"

cd "$STAGE_A_DIR"
mkdir -p "$LOG_DIR"

LOG_FILE="$LOG_DIR/stage_a_run_$(date +%Y%m%d_%H%M%S).log"

# Prevent overlapping Stage A executions.
LOCK_FILE="$STAGE_A_DIR/run_stage_a.lock"
exec 9>"$LOCK_FILE"

if ! flock -n 9; then
    echo "=== STAGE A SKIPPED: another run is still active: $(date -Iseconds) ===" |
        tee "$LOG_FILE"
    exit 0
fi

{
    echo "=== STAGE A START: $(date -Iseconds) ==="

    echo "[1/6] Synchronizing campaigns from Supabase to SQLite"
    "$PYTHON" sync_campaigns.py

    echo "[2/6] Synchronizing campaign content files"
    "$PYTHON" sync_campaign_content_files.py --apply

    echo "[3/6] Sending campaign change notifications"
    "$PYTHON" send_change_alert.py --email

    echo "[4/6] Scraping campaigns and recording public comment counts"
    "$PYTHON" scrape_from_sync.py

    echo "[5/6] Batch publishing public comment-count changes to Supabase"
    if ! "$PYTHON" sync_public_counts.py; then
        echo "WARNING: public-count batch failed; pending records will retry next run"
    fi

    echo "[6/6] Sending portal reports"
    "$PYTHON" send_report_portal.py --email

    echo "=== STAGE A COMPLETED: $(date -Iseconds) ==="

} 2>&1 | tee "$LOG_FILE"

# Remove Stage A logs older than seven days.
find "$LOG_DIR" -maxdepth 1 -type f -name "stage_a_run_*.log" -mtime +7 -delete
