#!/usr/bin/env bash
set -Eeuo pipefail

ROOT="/home/pi/hubspot_tiktok"
PYTHON="$ROOT/venv/bin/python3"
RUNNER="$ROOT/stage_b_weekend/run_weekend.py"
MODULE="stage_b_weekend.run_weekend"
LOG="$ROOT/logs/stage_b_weekend_cron.log"
STOP_AT="2026-12-14T10:00:00+02:00"

if [[ ! -x "$PYTHON" || ! -f "$RUNNER" ]]; then
    echo "Stage B Weekend runner or project Python environment is missing." >&2
    exit 2
fi

mkdir -p "$ROOT/logs" "$ROOT/stage_b_weekend/reports"

BACKUP="$HOME/crontab.before_stage_b_weekend.$(date +%Y%m%d_%H%M%S)"
TEMP="$(mktemp)"
trap 'rm -f "$TEMP"' EXIT

crontab -l > "$BACKUP" 2>/dev/null || : > "$BACKUP"

python3 - "$BACKUP" "$TEMP" "$PYTHON" "$RUNNER" "$MODULE" "$LOG" "$STOP_AT" <<'PY'
import sys

backup, output, python, runner, module, log, stop_at = sys.argv[1:]
with open(backup, encoding="utf-8") as stream:
    lines = stream.read().splitlines()

kept = []
for line in lines:
    if "stage_b_weekend/run_weekend.py" in line:
        continue
    if "stage_a_comment_count/run_stage_a.sh" in line and not line.lstrip().startswith("#"):
        line = "# TEMP PAUSED FOR STAGE B WEEKEND: " + line
    kept.append(line)

kept.extend([
    "",
    "# STAGE B WEEKEND COVERAGE TEST — auto-stops starting new runs at Monday 10:00 SAST",
    f"2,12,22,32,42,52 * * * * cd /home/pi/hubspot_tiktok && {python} -m {module} --once --stop-at {stop_at} >> {log} 2>&1",
    f"30 10 14 12 * test \"$(date +\\%Y)\" = 2026 && cd /home/pi/hubspot_tiktok && {python} -m {module} --final-report >> {log} 2>&1",
])

with open(output, "w", encoding="utf-8") as stream:
    stream.write("\n".join(kept).rstrip() + "\n")
PY

crontab "$TEMP"

echo "Stage B Weekend schedule installed."
echo "Previous crontab backup: $BACKUP"
echo
crontab -l | tail -n 8
