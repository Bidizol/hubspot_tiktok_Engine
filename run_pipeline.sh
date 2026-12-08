#!/usr/bin/env bash
# Strict sequential pipeline: Stage A -> Stage B -> Stage C.
# The global lock is held for the entire full-pipeline run.

set -Eeuo pipefail

ROOT="/home/pi/hubspot_tiktok"
PYTHON="$ROOT/venv/bin/python3"
STAGE_A="$ROOT/stage_a_comment_count/run_stage_a.sh"
STAGE_B="$ROOT/stage_b_scraper/run_stage_b_from_sqlite.py"
STAGE_C="$ROOT/stage_cd_ingest/stage_c.py"
LOG_DIR="$ROOT/logs"
LOCK_FILE="$ROOT/pipeline.lock"

STAGE_B_ONLY=0
DB_PATH=""
FORCE_CAMPAIGN_ID=""
LIMIT=0
DRY_RUN=0
DATA_DIR=""

while (($#)); do
    case "$1" in
        --stage-b-only) STAGE_B_ONLY=1; shift ;;
        --db) DB_PATH="${2:?Missing value for --db}"; shift 2 ;;
        --force-campaign-id) FORCE_CAMPAIGN_ID="${2:?Missing value for --force-campaign-id}"; shift 2 ;;
        --limit) LIMIT="${2:?Missing value for --limit}"; shift 2 ;;
        --dry-run) DRY_RUN=1; shift ;;
        --data-dir) DATA_DIR="${2:?Missing value for --data-dir}"; shift 2 ;;
        -h|--help)
            echo "Usage: run_pipeline.sh [--stage-b-only] [--db PATH] [--force-campaign-id ID] [--limit N] [--dry-run] [--data-dir PATH]"
            exit 0
            ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done

if ! [[ "$LIMIT" =~ ^[0-9]+$ ]]; then
    echo "--limit must be a non-negative integer" >&2
    exit 2
fi

# Stage A is never run in test/dry-run mode. Those options are Stage B-only.
if (( STAGE_B_ONLY == 0 )) && { (( DRY_RUN == 1 )) || [[ -n "$DB_PATH$FORCE_CAMPAIGN_ID$DATA_DIR" ]] || (( LIMIT > 0 )); }; then
    echo "Test/filter options require --stage-b-only; refusing to run Stage A with test arguments." >&2
    exit 2
fi

mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/pipeline_$(date +%Y%m%d_%H%M%S).log"

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "PIPELINE SKIPPED: another pipeline or Stage A run owns the global lock." | tee "$LOG_FILE"
    exit 0
fi

{
    echo "=== PIPELINE START: $(date -Iseconds) ==="

    if (( STAGE_B_ONLY == 0 )); then
        echo "=== STAGE A START ==="
        PIPELINE_LOCK_HELD=1 "$STAGE_A"
        echo "=== STAGE A EXITED SUCCESSFULLY ==="
    else
        echo "=== STAGE A SKIPPED: Stage B test mode ==="
    fi

    echo "=== STAGE B START ==="
    args=()
    [[ -n "$DB_PATH" ]] && args+=(--db "$DB_PATH")
    [[ -n "$FORCE_CAMPAIGN_ID" ]] && args+=(--force-campaign-id "$FORCE_CAMPAIGN_ID")
    (( LIMIT > 0 )) && args+=(--limit "$LIMIT")
    (( DRY_RUN == 1 )) && args+=(--dry-run)
    [[ -n "$DATA_DIR" ]] && args+=(--data-dir "$DATA_DIR")

    PIPELINE_LOCK_HELD=1 "$PYTHON" "$STAGE_B" "${args[@]}"
    echo "=== STAGE B EXITED SUCCESSFULLY ==="

    if (( STAGE_B_ONLY == 0 )); then
        echo "=== STAGE C START ==="
        PIPELINE_LOCK_HELD=1 "$PYTHON" "$STAGE_C"
        echo "=== STAGE C EXITED SUCCESSFULLY ==="
        echo "=== PIPELINE A -> B -> C COMPLETED: $(date -Iseconds) ==="
    else
        echo "=== STAGE C SKIPPED: Stage B-only test mode ==="
        echo "=== STAGE B-ONLY RUN COMPLETED: $(date -Iseconds) ==="
    fi
} 2>&1 | tee "$LOG_FILE"

find "$LOG_DIR" -maxdepth 1 -type f -name "pipeline_*.log" -mtime +7 -delete
