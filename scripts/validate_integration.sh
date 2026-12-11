#!/usr/bin/env bash
set -Eeuo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-$ROOT/venv/bin/python3}"

if [[ ! -x "$PYTHON" ]]; then
    echo "Python executable not found or not executable: $PYTHON" >&2
    exit 2
fi

cd "$ROOT"
export PYTHONPATH="$ROOT/stage_a_comment_count:$ROOT/stage_b_scraper:$ROOT/stage_cd_ingest${PYTHONPATH:+:$PYTHONPATH}"

echo "=== Python syntax compilation ==="
"$PYTHON" -m compileall -q stage_a_comment_count stage_b_scraper stage_cd_ingest

echo
echo "=== Test runner availability ==="
if ! "$PYTHON" -m pytest --version; then
    echo "pytest is required because the suite includes pytest-style tests and fixtures." >&2
    echo "Install it in the project virtual environment, then rerun this script." >&2
    exit 2
fi

echo
echo "=== Complete unit test suite ==="
"$PYTHON" -m pytest -v \
    stage_a_comment_count/tests \
    stage_b_scraper/tests \
    stage_cd_ingest/tests

echo
echo "=== INTEGRATION VALIDATION PASSED ==="
