#!/usr/bin/env bash

# STAGE A: Campaign synchronization and local public comment-count monitoring.
# Directory is resolved relative to this script so the checkout is portable.

set -Eeuo pipefail

STAGE_A_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd -- "$STAGE_A_DIR/.." && pwd)"
PYTHON="${PYTHON:-$PROJECT_ROOT/venv/bin/python3}"
LOG_DIR="$PROJECT_ROOT/logs"

cd "$STAGE_A_DIR"
mkdir -p "$LOG_DIR"

LOG_FILE="$LOG_DIR/stage_a_run_$(date +%Y%m%d_%H%M%S).log"

# A direct/cron Stage A run must own the same global lock as the full pipeline.
# The pipeline runner sets PIPELINE_LOCK_HELD=1 after acquiring that lock itself.
if [[ "${PIPELINE_LOCK_HELD:-0}" != "1" ]]; then
    PIPELINE_LOCK_FILE="${PIPELINE_LOCK_PATH:-$PROJECT_ROOT/pipeline.lock}"
    exec 8>"$PIPELINE_LOCK_FILE"
    if ! flock -n 8; then
        echo "=== STAGE A SKIPPED: another pipeline stage owns the global lock: $(date -Iseconds) ===" |
            tee "$LOG_FILE"
        exit 0
    fi
fi

# Keep the Stage A-specific lock as a second guard against duplicate Stage A runs.
if [[ "${STAGE_A_LOCK_HELD:-0}" != "1" ]]; then
    LOCK_FILE="$STAGE_A_DIR/run_stage_a.lock"
    exec 9>"$LOCK_FILE"

    if ! flock -n 9; then
        echo "=== STAGE A LOCK ERROR: another Stage A process is active: $(date -Iseconds) ===" |
            tee "$LOG_FILE"
        exit 2
    fi
else
    echo "=== STAGE A: using lock held by pipeline runner ==="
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

    echo "[5/6] Sending portal reports"
    "$PYTHON" send_report_portal.py --email

    echo "[6/6] Batch syncing public comment counts from SQLite to Supabase"
    "$PYTHON" sync_public_counts.py

    echo "=== STAGE A COMPLETED: $(date -Iseconds) ==="

} 2>&1 | tee "$LOG_FILE"

# Remove Stage A logs older than seven days.
find "$LOG_DIR" -maxdepth 1 -type f -name "stage_a_run_*.log" -mtime +7 -delete
