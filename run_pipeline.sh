#!/usr/bin/env bash
# Strict sequential pipeline: Stage A -> Stage B -> Stage C -> Supabase -> HubSpot -> SQLite reconciliation.
# The global lock is held for the entire run.

set -Eeuo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PRODUCTION_ROOT="/home/pi/hubspot_tiktok"
PYTHON="$ROOT/venv/bin/python3"
STAGE_A="$ROOT/stage_a_comment_count/run_stage_a.sh"
STAGE_B="$ROOT/stage_b_scraper/run_stage_b_from_sqlite.py"
STAGE_C="$ROOT/stage_cd_ingest/stage_c.py"
STAGE_SYNC="$ROOT/stage_cd_ingest/sync_leads_to_supabase.py"
STAGE_DEALS="$ROOT/stage_cd_ingest/hubspot_deal_worker.py"
STAGE_RECONCILE="$ROOT/stage_cd_ingest/reconcile_deal_state_to_sqlite.py"
LOG_DIR="$ROOT/logs"
LOCK_FILE="$ROOT/pipeline.lock"

STAGE_B_ONLY=0
ISOLATED_TEST=0
DB_PATH=""
CONTENT_DIR=""
DATA_DIR=""
STAGE_A_STUB=""
LIMIT=0
FORCE_CAMPAIGN_ID=""
DRY_RUN=0

usage() {
    cat <<'USAGE'
Production:
  run_pipeline.sh [--stage-b-only] [--limit N]

Isolated pipeline-control test (never runs real Stage A or scrapes TikTok):
  run_pipeline.sh --isolated-test --db PATH --content-dir PATH
                  --data-dir PATH --stage-a-stub PATH --python PATH

The isolated mode requires an existing copied SQLite database and an existing
isolated Content directory. Stage A is replaced by the supplied stub. Stage B
runs with --dry-run. Stage C runs against the same copied database and Content
directory, and may write local test leads.
USAGE
}

while (($#)); do
    case "$1" in
        --stage-b-only) STAGE_B_ONLY=1; shift ;;
        --isolated-test) ISOLATED_TEST=1; shift ;;
        --db) DB_PATH="${2:?Missing value for --db}"; shift 2 ;;
        --content-dir) CONTENT_DIR="${2:?Missing value for --content-dir}"; shift 2 ;;
        --data-dir) DATA_DIR="${2:?Missing value for --data-dir}"; shift 2 ;;
        --stage-a-stub) STAGE_A_STUB="${2:?Missing value for --stage-a-stub}"; shift 2 ;;
        --python) PYTHON="${2:?Missing value for --python}"; shift 2 ;;
        --limit) LIMIT="${2:?Missing value for --limit}"; shift 2 ;;
        --force-campaign-id) FORCE_CAMPAIGN_ID="${2:?Missing value for --force-campaign-id}"; shift 2 ;;
        --dry-run) DRY_RUN=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown argument: $1" >&2; usage >&2; exit 2 ;;
    esac
done

if ! [[ "$LIMIT" =~ ^[0-9]+$ ]]; then
    echo "--limit must be a non-negative integer" >&2
    exit 2
fi

if (( ISOLATED_TEST == 1 )); then
    if (( STAGE_B_ONLY == 1 )); then
        echo "--stage-b-only cannot be combined with --isolated-test" >&2
        exit 2
    fi
    if [[ -z "$DB_PATH" || -z "$CONTENT_DIR" || -z "$DATA_DIR" || -z "$STAGE_A_STUB" ]]; then
        echo "Isolated mode requires --db, --content-dir, --data-dir and --stage-a-stub." >&2
        exit 2
    fi
    if (( LIMIT != 0 || DRY_RUN != 0 )) || [[ -n "$FORCE_CAMPAIGN_ID" ]]; then
        echo "--limit, --dry-run and --force-campaign-id are not accepted in isolated pipeline mode." >&2
        exit 2
    fi

    DB_PATH="$(realpath -e -- "$DB_PATH")"
    CONTENT_DIR="$(realpath -e -- "$CONTENT_DIR")"
    DATA_DIR="$(realpath -m -- "$DATA_DIR")"
    STAGE_A_STUB="$(realpath -e -- "$STAGE_A_STUB")"
    EXPECTED_STAGE_A_STUB="$(realpath -e -- "$ROOT/tests/fixtures/stage_a_safe_stub.sh")"
    if [[ "$STAGE_A_STUB" != "$EXPECTED_STAGE_A_STUB" ]]; then
        echo "Refusing isolated test: only the checked-in no-op Stage A stub is permitted." >&2
        exit 2
    fi
    PYTHON="$(realpath -e -- "$PYTHON")"

    [[ -f "$DB_PATH" ]] || { echo "Test database is not a regular file." >&2; exit 2; }
    [[ -d "$CONTENT_DIR" ]] || { echo "Test Content path is not a directory." >&2; exit 2; }
    [[ -f "$STAGE_A_STUB" && -r "$STAGE_A_STUB" ]] || {
        echo "Stage A stub must be a readable regular file." >&2; exit 2;
    }
    [[ -x "$PYTHON" ]] || { echo "Python executable is not executable." >&2; exit 2; }

    # Explicitly block the known production paths even if accidentally supplied.
    for candidate in "$DB_PATH" "$CONTENT_DIR" "$DATA_DIR"; do
        case "$candidate" in
            "$PRODUCTION_ROOT"|"$PRODUCTION_ROOT"/*)
                echo "Refusing isolated test: a path inside the production root was supplied: $candidate" >&2
                exit 2
                ;;
        esac
    done
    mkdir -p -- "$DATA_DIR"
else
    if [[ "$ROOT" != "$PRODUCTION_ROOT" ]]; then
        echo "Refusing normal pipeline mode outside the production checkout: $ROOT" >&2
        echo "Use --isolated-test for non-production worktrees." >&2
        exit 2
    fi
    if (( STAGE_B_ONLY == 0 )) && [[ -n "$DB_PATH$CONTENT_DIR$DATA_DIR$STAGE_A_STUB$FORCE_CAMPAIGN_ID" || "$DRY_RUN" == "1" || "$LIMIT" != "0" ]]; then
        echo "Stage B test/filter options require --stage-b-only (or --isolated-test with its required paths)." >&2
        exit 2
    fi
    if (( STAGE_B_ONLY == 1 )) && [[ -n "$STAGE_A_STUB" ]]; then
        echo "--stage-a-stub is valid only with --isolated-test." >&2
        exit 2
    fi
fi

for required in "$PYTHON" "$STAGE_B" "$STAGE_C" "$STAGE_SYNC" "$STAGE_DEALS" "$STAGE_RECONCILE"; do
    [[ -f "$required" ]] || { echo "Required pipeline file missing: $required" >&2; exit 2; }
done
if (( ISOLATED_TEST == 0 )); then
    [[ -f "$STAGE_A" ]] || { echo "Stage A runner missing: $STAGE_A" >&2; exit 2; }
fi

mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/pipeline_$(date +%Y%m%d_%H%M%S).log"

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "PIPELINE SKIPPED: another pipeline or Stage A run owns the global lock." | tee "$LOG_FILE"
    exit 0
fi

{
    PIPELINE_STATUS=0
    echo "=== PIPELINE START: $(date -Iseconds) ==="

    if (( ISOLATED_TEST == 1 )); then
        echo "=== ISOLATED TEST MODE: real Stage A and TikTok scraping are disabled ==="
        echo "=== STAGE A STUB START ==="
        PIPELINE_LOCK_HELD=1 \
        PIPELINE_TEST_MODE=1 \
        PIPELINE_DB_PATH="$DB_PATH" \
        PIPELINE_CONTENT_DIR="$CONTENT_DIR" \
        PIPELINE_DATA_DIR="$DATA_DIR" \
            bash "$STAGE_A_STUB"
        echo "=== STAGE A STUB EXITED SUCCESSFULLY ==="

        echo "=== STAGE B START (DRY RUN; NO SCRAPING) ==="
        PIPELINE_LOCK_HELD=1 "$PYTHON" "$STAGE_B" \
            --db "$DB_PATH" --content-dir "$CONTENT_DIR" \
            --data-dir "$DATA_DIR" --dry-run
        echo "=== STAGE B DRY RUN EXITED SUCCESSFULLY ==="

        echo "=== STAGE C START (COPIED DATABASE) ==="
        PIPELINE_LOCK_HELD=1 "$PYTHON" "$STAGE_C" \
            --db "$DB_PATH" --content-dir "$CONTENT_DIR"
        echo "=== STAGE C EXITED SUCCESSFULLY ==="
        echo "=== ISOLATED PIPELINE A -> B -> C CONTROL TEST COMPLETED ==="
    else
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
        [[ -n "$CONTENT_DIR" ]] && args+=(--content-dir "$CONTENT_DIR")
        [[ -n "$DATA_DIR" ]] && args+=(--data-dir "$DATA_DIR")
        [[ -n "$FORCE_CAMPAIGN_ID" ]] && args+=(--force-campaign-id "$FORCE_CAMPAIGN_ID")
        (( LIMIT > 0 )) && args+=(--limit "$LIMIT")
        (( DRY_RUN == 1 )) && args+=(--dry-run)
        if PIPELINE_LOCK_HELD=1 "$PYTHON" "$STAGE_B" "${args[@]}"; then
            echo "=== STAGE B COMPLETED ==="
        else
            stage_b_rc=$?
            PIPELINE_STATUS=1
            echo "=== STAGE B REPORTED FAILURES (exit $stage_b_rc); continuing with completed campaigns ==="
        fi

        if (( STAGE_B_ONLY == 0 )); then
            echo "=== STAGE C START ==="
            if PIPELINE_LOCK_HELD=1 "$PYTHON" "$STAGE_C"; then
                echo "=== STAGE C COMPLETED ==="
            else
                stage_c_rc=$?
                PIPELINE_STATUS=1
                echo "=== STAGE C REPORTED FAILURES (exit $stage_c_rc); continuing with existing local leads ==="
            fi

            echo "=== SUPABASE LEAD SYNC START ==="
            if PIPELINE_LOCK_HELD=1 "$PYTHON" "$STAGE_SYNC" --apply; then
                echo "=== SUPABASE LEAD SYNC COMPLETED ==="
            else
                sync_rc=$?
                PIPELINE_STATUS=1
                echo "=== SUPABASE LEAD SYNC REPORTED FAILURES (exit $sync_rc) ==="
            fi

            echo "=== HUBSPOT DEAL WORKER START ==="
            if PIPELINE_LOCK_HELD=1 "$PYTHON" "$STAGE_DEALS" --apply --limit 300; then
                echo "=== HUBSPOT DEAL WORKER COMPLETED ==="
            else
                deals_rc=$?
                PIPELINE_STATUS=1
                echo "=== HUBSPOT DEAL WORKER REPORTED FAILURES (exit $deals_rc) ==="
            fi

            echo "=== SQLITE DEAL STATE RECONCILIATION START ==="
            if PIPELINE_LOCK_HELD=1 "$PYTHON" "$STAGE_RECONCILE"; then
                echo "=== SQLITE DEAL STATE RECONCILIATION COMPLETED ==="
            else
                reconcile_rc=$?
                PIPELINE_STATUS=1
                echo "=== SQLITE DEAL STATE RECONCILIATION REPORTED FAILURES (exit $reconcile_rc) ==="
            fi
            echo "=== FULL PIPELINE FINISHED: $(date -Iseconds); status=$PIPELINE_STATUS ==="
        else
            echo "=== STAGE C AND DOWNSTREAM SYNC SKIPPED: Stage B-only mode ==="
            echo "=== STAGE B-ONLY RUN COMPLETED: $(date -Iseconds) ==="
        fi
    fi
    exit "$PIPELINE_STATUS"
} 2>&1 | tee "$LOG_FILE"

find "$LOG_DIR" -maxdepth 1 -type f -name "pipeline_*.log" -mtime +7 -delete
