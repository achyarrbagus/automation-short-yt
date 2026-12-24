#!/usr/bin/env python3
"""Run one daily production per auto-enabled channel profile at that profile's local time.

The app (web_ui.py) runs this loop in a thread; it can also run on its own with `python scripts/scheduler.py`.
"""
import datetime as dt
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import profiles
import store

root = Path(__file__).resolve().parent.parent
zone = ZoneInfo(os.environ.get('AUTOMATION_TIMEZONE', 'Asia/Jakarta'))
current = None  # profile name of the production in progress, for the UI


def state_file(profile):
    return profile['outputs'] / 'scheduler-state.json'


def due(profile, now):
    at = now.replace(hour=int(profile['hour']), minute=int(profile['minute']), second=0, microsecond=0)
    previous = json.loads(state_file(profile).read_text()) if state_file(profile).exists() else {}
    return now >= at and previous.get('date') != now.date().isoformat()


def run(profile, today, log=None):
    global current
    state = state_file(profile)
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({'date': today, 'status': 'started'}))
    current = profile['name']
    try:
        result = subprocess.run([sys.executable, str(root / 'scripts/run_daily.py'), '--date', today,
                                 '--profile', profile['name'], '--upload'], cwd=root, stdin=subprocess.DEVNULL, env=store.environ(),
                                stdout=log, stderr=subprocess.STDOUT if log else None)
    finally:
        current = None
    state.write_text(json.dumps({'date': today, 'status': 'success' if result.returncode == 0 else 'failed', 'exit_code': result.returncode}))
    return result.returncode


def loop(enabled=lambda: True, log_path=None):
    while True:
        # Reload every minute so profile edits apply without a restart.
        try:
            auto = [p for p in profiles.all_profiles() if p['auto']] if enabled() else []
        except (ValueError, OSError, json.JSONDecodeError) as error:
            print(f'Profile error: {error}', flush=True)
            auto = []
        for profile in auto:
            now = dt.datetime.now(zone)
            if not enabled() or not due(profile, now):
                continue
            today = now.date().isoformat()
            if log_path:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                with log_path.open('a', encoding='utf-8') as log:
                    log.write(f'--- {now.isoformat(timespec="seconds")} {profile["name"]} {today}\n')
                    log.flush()
                    code = run(profile, today, log)
            else:
                code = run(profile, today)
            print(f'Daily job {profile["name"]} {today}: exit {code}', flush=True)
        time.sleep(60)


if __name__ == '__main__':
    loop()
