#!/usr/bin/env bash
# Sequential Stage A -> Stage B runner.
# Stage C will be added only after its input/output contract is verified.

set -Eeuo pipefail

ROOT="/home/pi/hubspot_tiktok"
STAGE_A_DIR="$ROOT/stage_a_comment_count"
STAGE_A_RUNNER="$STAGE_A_DIR/run_stage_a.sh"
STAGE_B_RUNNER="$ROOT/stage_b_scraper/run_stage_b_from_sqlite.py"
PYTHON="$ROOT/venv/bin/python3"
DB_FILE="$STAGE_A_DIR/tiktok_metrics.db"
LOG_DIR="$ROOT/logs"
LOCK_FILE="$ROOT/pipeline.lock"

mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/pipeline_ab_$(date +%Y%m%d_%H%M%S).log"

# One lock covers the complete A -> B sequence.
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "PIPELINE SKIPPED: another pipeline run is active: $(date -Iseconds)" |
        tee "$LOG_FILE"
    exit 0
fi

# Also hold Stage A's existing lock for the whole pipeline. This prevents an
# existing direct/cron Stage A invocation from starting while Stage B runs.
exec 8>"$STAGE_A_DIR/run_stage_a.lock"
if ! flock -n 8; then
    echo "PIPELINE SKIPPED: a standalone Stage A run is already active: $(date -Iseconds)" |
        tee "$LOG_FILE"
    exit 0
fi

{
    echo "=== PIPELINE A -> B START: $(date -Iseconds) ==="

    echo "=== RUNNING STAGE A ==="
    PIPELINE_LOCK_HELD=1 STAGE_A_LOCK_HELD=1 "$STAGE_A_RUNNER"
    echo "=== STAGE A EXITED SUCCESSFULLY ==="

    echo "=== RUNNING STAGE B ==="
    PIPELINE_LOCK_HELD=1 "$PYTHON" "$STAGE_B_RUNNER" --db "$DB_FILE"
    echo "=== STAGE B EXITED SUCCESSFULLY ==="

    echo "=== PIPELINE A -> B COMPLETED: $(date -Iseconds) ==="
    echo "Stage C is not connected yet; it will be added after the Stage B handoff is verified."

} 2>&1 | tee "$LOG_FILE"

find "$LOG_DIR" -maxdepth 1 -type f -name "pipeline_ab_*.log" -mtime +14 -delete
