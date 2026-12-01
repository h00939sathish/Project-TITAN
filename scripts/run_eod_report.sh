#!/usr/bin/env bash
# End-of-day TITAN paper & debate report. Runs 16:05 ET daily.
cd "/d/projects/Project TITAN" || exit 1
DAY=$(TZ=America/New_York date +%F)
PYTHON="python"
if [ -x ".venv/Scripts/python.exe" ]; then
  PYTHON=".venv/Scripts/python.exe"
fi
"$PYTHON" scripts/daily_telegram_report.py "$DAY" --label EOD
exec "$PYTHON" scripts/run_eod_debate.py "$DAY" --send-telegram
