#!/usr/bin/env python3
"""Run a single daily production at the configured local time."""
import datetime as dt
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

root = Path(__file__).resolve().parent.parent
zone = ZoneInfo(os.environ.get('AUTOMATION_TIMEZONE', 'Asia/Jakarta'))
hour = int(os.environ.get('AUTOMATION_HOUR', '8'))
minute = int(os.environ.get('AUTOMATION_MINUTE', '0'))
if not (0 <= hour <= 23 and 0 <= minute <= 59):
    raise SystemExit('Invalid automation hour or minute')
state = root / 'outputs' / 'scheduler-state.json'
state.parent.mkdir(parents=True, exist_ok=True)
while True:
    now = dt.datetime.now(zone)
    due = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    previous = json.loads(state.read_text()) if state.exists() else {}
    if now >= due and previous.get('date') != now.date().isoformat():
        today = now.date().isoformat()
        state.write_text(json.dumps({'date': today, 'status': 'started'}))
        result = subprocess.run([sys.executable, str(root / 'scripts/run_daily.py'), '--date', today, '--upload'])
        state.write_text(json.dumps({'date': today, 'status': 'success' if result.returncode == 0 else 'failed', 'exit_code': result.returncode}))
        print(f'Daily job {today}: exit {result.returncode}', flush=True)
    time.sleep(60)
