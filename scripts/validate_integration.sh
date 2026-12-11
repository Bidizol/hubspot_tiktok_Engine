#!/usr/bin/env bash
set -Eeuo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-$ROOT/venv/bin/python3}"

if [[ ! -x "$PYTHON" ]]; then
    echo "Python executable not found or not executable: $PYTHON" >&2
    exit 2
fi

cd "$ROOT"

echo "=== Python syntax compilation ==="
"$PYTHON" -m compileall -q stage_a_comment_count stage_b_scraper stage_cd_ingest

echo
echo "=== Unit test discovery ==="
for test_dir in \
    stage_a_comment_count/tests \
    stage_b_scraper/tests \
    stage_cd_ingest/tests
do
    if [[ -d "$test_dir" ]]; then
        echo
        echo "--- $test_dir ---"
        "$PYTHON" -m unittest discover -v -s "$test_dir" -p 'test_*.py'
    fi
done

echo
echo "=== INTEGRATION VALIDATION PASSED ==="
