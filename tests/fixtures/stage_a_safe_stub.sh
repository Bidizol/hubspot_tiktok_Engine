#!/usr/bin/env bash
# Safe Stage A stand-in for isolated pipeline-control tests.
# It intentionally performs no database, Supabase, HubSpot, or filesystem writes.
set -Eeuo pipefail

[[ "${PIPELINE_TEST_MODE:-0}" == "1" ]] || {
    echo "Refusing to run outside PIPELINE_TEST_MODE=1" >&2
    exit 90
}
[[ -n "${PIPELINE_DB_PATH:-}" && -f "$PIPELINE_DB_PATH" ]] || {
    echo "Expected copied SQLite database was not supplied." >&2
    exit 91
}
[[ -n "${PIPELINE_CONTENT_DIR:-}" && -d "$PIPELINE_CONTENT_DIR" ]] || {
    echo "Expected isolated Content directory was not supplied." >&2
    exit 92
}
[[ -n "${PIPELINE_DATA_DIR:-}" ]] || {
    echo "Expected isolated data directory was not supplied." >&2
    exit 93
}

echo "SAFE STAGE A STUB: verified isolated test paths; no Stage A operations performed."
if [[ "${PIPELINE_TEST_STAGE_A_EXIT:-0}" != "0" ]]; then
    exit "$PIPELINE_TEST_STAGE_A_EXIT"
fi
