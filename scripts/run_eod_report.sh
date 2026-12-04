#!/usr/bin/env bash
# End-of-day TITAN paper & debate report.
# Runs daily_telegram_report.py (EOD) and run_eod_debate.py (--send-telegram).
#
# Usage:
#   scripts/run_eod_report.sh [YYYY-MM-DD]
#   scripts/run_eod_report.sh --if-live [YYYY-MM-DD] [--delay-minutes N]
#   scripts/run_eod_report.sh --wait [--delay-minutes N] [--poll-seconds N]
#   scripts/run_eod_report.sh --watch [--delay-minutes N] [--poll-seconds N]
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT_DIR" || exit 1

PYTHON="${TITAN_PYTHON:-python}"
if [ -x ".venv/Scripts/python.exe" ]; then
  PYTHON=".venv/Scripts/python.exe"
elif [ -x ".venv/bin/python" ]; then
  PYTHON=".venv/bin/python"
fi

for arg in "$@"; do
  case "$arg" in
    --if-live|--wait|--watch|--delay-minutes|--delay-minutes=*|--poll-seconds|--poll-seconds=*|--state-path|--state-path=*|--help|-h)
      exec "$PYTHON" scripts/eod_report_watcher.py "$@"
      ;;
  esac
done

DAY="${1:-$(TZ=America/New_York date +%F)}"
"$PYTHON" scripts/daily_telegram_report.py "$DAY" --label EOD
rc1=$?
"$PYTHON" scripts/run_eod_debate.py "$DAY" --send-telegram
rc2=$?
if [ "$rc1" -ne 0 ]; then
  exit "$rc1"
fi
exit "$rc2"
