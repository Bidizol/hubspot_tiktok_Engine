#!/usr/bin/env bash
# Production pipeline: Stage A -> Stage B -> Stage C -> Supabase -> HubSpot -> SQLite.
set -Eeuo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="$ROOT/venv/bin/python3"
STAGE_A="$ROOT/stage_a_comment_count/run_stage_a.sh"
STAGE_B="$ROOT/stage_b_scraper/run_stage_b_from_sqlite.py"
STAGE_C="$ROOT/stage_cd_ingest/stage_c.py"
STAGE_SYNC="$ROOT/stage_cd_ingest/sync_leads_to_supabase.py"
STAGE_DEALS="$ROOT/stage_cd_ingest/hubspot_deal_worker.py"
STAGE_RECONCILE="$ROOT/stage_cd_ingest/reconcile_deal_state_to_sqlite.py"
LOG_DIR="$ROOT/logs"
LOCK_FILE="$ROOT/pipeline.lock"

for required in "$PYTHON" "$STAGE_A" "$STAGE_B" "$STAGE_C" "$STAGE_SYNC" "$STAGE_DEALS" "$STAGE_RECONCILE"; do
    [[ -f "$required" ]] || { echo "Required production file missing: $required" >&2; exit 2; }
done
[[ -x "$PYTHON" ]] || { echo "Python environment is missing or not executable: $PYTHON" >&2; exit 2; }

mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/pipeline_$(date +%Y%m%d_%H%M%S).log"

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "PIPELINE SKIPPED: another pipeline process owns the global lock." | tee "$LOG_FILE"
    exit 0
fi

PIPELINE_STATUS=0
{
    echo "=== PRODUCTION PIPELINE START: $(date -Iseconds) ==="

    echo "=== STAGE A START ==="
    if PIPELINE_LOCK_HELD=1 "$STAGE_A"; then
        echo "=== STAGE A COMPLETED ==="
    else
        rc=$?
        PIPELINE_STATUS=1
        echo "=== STAGE A FAILED (exit $rc); stopping downstream stages because campaign state may be stale ==="
        exit "$PIPELINE_STATUS"
    fi

    echo "=== STAGE B START ==="
    if PIPELINE_LOCK_HELD=1 "$PYTHON" "$STAGE_B" --stage-c-after-each; then
        echo "=== STAGE B COMPLETED ==="
    else
        rc=$?
        PIPELINE_STATUS=1
        echo "=== STAGE B REPORTED FAILURES (exit $rc); continuing with campaigns that completed successfully ==="
    fi

    echo "=== STAGE C START ==="
    if PIPELINE_LOCK_HELD=1 "$PYTHON" "$STAGE_C"; then
        echo "=== STAGE C COMPLETED ==="
    else
        rc=$?
        PIPELINE_STATUS=1
        echo "=== STAGE C REPORTED FAILURES (exit $rc); continuing with existing local leads ==="
    fi

    echo "=== SUPABASE LEAD SYNC START ==="
    if PIPELINE_LOCK_HELD=1 "$PYTHON" "$STAGE_SYNC" --apply; then
        echo "=== SUPABASE LEAD SYNC COMPLETED ==="
    else
        rc=$?
        PIPELINE_STATUS=1
        echo "=== SUPABASE LEAD SYNC FAILED (exit $rc) ==="
    fi

    echo "=== HUBSPOT DEAL WORKER START ==="
    if PIPELINE_LOCK_HELD=1 PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}" "$PYTHON" "$STAGE_DEALS" --apply --limit 300; then
        echo "=== HUBSPOT DEAL WORKER COMPLETED ==="
    else
        rc=$?
        PIPELINE_STATUS=1
        echo "=== HUBSPOT DEAL WORKER FAILED (exit $rc) ==="
    fi

    echo "=== SQLITE DEAL STATE RECONCILIATION START ==="
    if PIPELINE_LOCK_HELD=1 "$PYTHON" "$STAGE_RECONCILE"; then
        echo "=== SQLITE DEAL STATE RECONCILIATION COMPLETED ==="
    else
        rc=$?
        PIPELINE_STATUS=1
        echo "=== SQLITE DEAL STATE RECONCILIATION FAILED (exit $rc) ==="
    fi

    echo "=== PRODUCTION PIPELINE FINISHED: $(date -Iseconds); status=$PIPELINE_STATUS ==="
    exit "$PIPELINE_STATUS"
} 2>&1 | tee "$LOG_FILE"

find "$LOG_DIR" -maxdepth 1 -type f -name "pipeline_*.log" -mtime +14 -delete
