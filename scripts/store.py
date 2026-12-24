#!/usr/bin/env python3
"""App database (SQLite, credentials/studio.db): channel profiles and app settings.

Settings saved from the UI win over the environment and .env, which stay as a fallback.
The file holds secrets, so it lives in credentials/ (outside Git and the Docker image).
"""
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / 'credentials' / 'studio.db'
LEGACY_PROFILES = ROOT / 'profiles'
NAME = re.compile(r'^[a-z0-9][a-z0-9-]{0,39}$')
# key: (label, secret)
SETTINGS = {
    'TIKTOK_CLIENT_KEY': ('TikTok client key', True),
    'TIKTOK_CLIENT_SECRET': ('TikTok client secret', True),
    'ELEVENLABS_API_KEY': ('ElevenLabs API key', True),
    'ELEVENLABS_VOICE_ID': ('ElevenLabs voice ID default', False),
    'ELEVENLABS_MODEL_ID': ('ElevenLabs model ID', False),
    'AUTOMATION_AGENT': ('Agent default', False),
}


_ready = False


@contextmanager
def connect(write=False):
    """One short transaction; committed on success, rolled back on error."""
    global _ready
    fresh = not DB.exists()
    DB.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB, timeout=30, isolation_level=None)
    try:
        if fresh:
            DB.chmod(0o600)
        if not _ready:
            con.execute('BEGIN IMMEDIATE')
            con.execute('CREATE TABLE IF NOT EXISTS profiles (name TEXT PRIMARY KEY, data TEXT NOT NULL)')
            con.execute('CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            con.execute('CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            import_legacy(con)
            con.execute('COMMIT')
            _ready = True
        # Writers take the lock up front so a read-then-write never fails half way.
        con.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        yield con
        con.execute('COMMIT')
    except BaseException:
        if con.in_transaction:
            con.execute('ROLLBACK')
        raise
    finally:
        con.close()


def import_legacy(con):
    """Copy profiles/*.json into the database once; afterwards the database is the only source."""
    if con.execute("SELECT 1 FROM meta WHERE key = 'profiles_imported'").fetchone():
        return
    for file in sorted(LEGACY_PROFILES.glob('*.json')):
        if NAME.match(file.stem):
            data = json.loads(file.read_text(encoding='utf-8'))
            con.execute('INSERT OR IGNORE INTO profiles (name, data) VALUES (?, ?)',
                        (file.stem, json.dumps(data, ensure_ascii=False)))
    con.execute("INSERT INTO meta (key, value) VALUES ('profiles_imported', '1')")


def dotenv(key):
    file = ROOT / '.env'
    if file.exists():
        for line in file.read_text(encoding='utf-8').splitlines():
            if line.startswith(key + '='):
                return line.split('=', 1)[1].strip()
    return ''


def saved():
    with connect() as con:
        return dict(con.execute('SELECT key, value FROM settings'))


def setting(key, default=''):
    return saved().get(key) or os.environ.get(key) or dotenv(key) or default


def environ():
    """Environment for child processes, with the saved settings applied."""
    return {**os.environ, **saved()}


def save_settings(values):
    """values: key -> new value; None or '' removes the saved value so the .env fallback applies."""
    unknown = set(values) - set(SETTINGS)
    if unknown:
        raise ValueError(f'Pengaturan tidak dikenal: {", ".join(sorted(unknown))}')
    with connect(write=True) as con:
        for key, value in values.items():
            value = (value or '').strip()
            if value:
                con.execute('INSERT INTO settings (key, value) VALUES (?, ?) '
                            'ON CONFLICT(key) DO UPDATE SET value = excluded.value', (key, value))
            else:
                con.execute('DELETE FROM settings WHERE key = ?', (key,))


def describe():
    """Settings for the UI; secret values never leave the server, only a short hint."""
    app = saved()
    out = []
    for key, (label, secret) in SETTINGS.items():
        fallback = os.environ.get(key) or dotenv(key)
        value = app.get(key) or fallback
        out.append({'key': key, 'label': label, 'secret': secret,
                    'source': 'app' if app.get(key) else 'env' if fallback else None,
                    'value': None if secret else app.get(key, ''),
                    'fallback': None if secret else fallback,
                    'hint': '••••' + value[-4:] if secret and len(value) >= 8 else '••••' if secret and value else ''})
    return out
