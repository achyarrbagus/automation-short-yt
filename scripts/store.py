#!/usr/bin/env python3
"""App database (SQLite, credentials/studio.db): channel profiles, app settings and custom model providers.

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
    'INSTAGRAM_APP_ID': ('Meta app ID (Instagram)', False),
    'INSTAGRAM_APP_SECRET': ('Meta app secret (Instagram)', True),
    'INSTAGRAM_REDIRECT_PORT': ('Port callback login Instagram (default 3456)', False),
    'INSTAGRAM_CONFIG_ID': ('Configuration ID Facebook Login for Business (opsional)', False),
    'ELEVENLABS_API_KEY': ('ElevenLabs API key', True),
    'ELEVENLABS_VOICE_ID': ('ElevenLabs voice ID default', False),
    'ELEVENLABS_MODEL_ID': ('ElevenLabs model ID', False),
    'AUTOMATION_AGENT': ('Agent default', False),
}
# Custom model providers by API format; each runs through the agent CLI that speaks that format.
PROVIDER_TYPES = {'openai': 'OpenAI-compatible', 'anthropic': 'Claude API (Anthropic)'}
MODEL = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$')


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
            con.execute('CREATE TABLE IF NOT EXISTS providers (name TEXT PRIMARY KEY, data TEXT NOT NULL)')
            con.execute('CREATE TABLE IF NOT EXISTS accounts (agent TEXT, name TEXT, data TEXT NOT NULL, '
                        'PRIMARY KEY (agent, name))')
            con.execute('CREATE TABLE IF NOT EXISTS account_limits (agent TEXT, name TEXT, until TEXT NOT NULL, '
                        'error TEXT NOT NULL, PRIMARY KEY (agent, name))')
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


def providers():
    """Custom providers by name, including their API keys; server side only."""
    with connect() as con:
        return {name: json.loads(data) for name, data in con.execute('SELECT name, data FROM providers ORDER BY name')}


def provider(name):
    found = providers().get(name)
    if not found:
        raise ValueError(f'Provider {name!r} tidak ditemukan')
    return found


def save_provider(name, data):
    """Create or replace one provider; an empty api_key keeps the saved key."""
    if not NAME.match(name or ''):
        raise ValueError('Nama provider: huruf kecil, angka dan tanda hubung')
    kind = data.get('type')
    if kind not in PROVIDER_TYPES:
        raise ValueError('Format provider tidak valid')
    base_url = str(data.get('base_url') or '').strip().rstrip('/')
    if not re.match(r'^https?://[^\s/]+', base_url):
        raise ValueError('Base URL harus diawali http:// atau https://')
    models = data.get('models')
    if isinstance(models, str):
        models = models.replace('\n', ',').split(',')
    models = list(dict.fromkeys(m.strip() for m in models or [] if m.strip()))
    if not models or len(models) > 30 or not all(MODEL.match(m) for m in models):
        raise ValueError('Isi 1-30 nama model, dipisah koma')
    with connect(write=True) as con:
        row = con.execute('SELECT data FROM providers WHERE name = ?', (name,)).fetchone()
        key = str(data.get('api_key') or '').strip() or (json.loads(row[0]).get('api_key', '') if row else '')
        record = {'type': kind, 'label': str(data.get('label') or '').strip()[:60] or name,
                  'base_url': base_url, 'api_key': key, 'models': models}
        con.execute('INSERT INTO providers (name, data) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET data = excluded.data',
                    (name, json.dumps(record, ensure_ascii=False)))


def delete_provider(name):
    with connect(write=True) as con:
        con.execute('DELETE FROM providers WHERE name = ?', (name,))
        con.execute('DELETE FROM account_limits WHERE agent = ? AND name = ?', ('provider', name))


def describe_providers():
    """Providers for the UI, with only a hint of the key."""
    return [{'name': name, 'type': p['type'], 'label': p['label'], 'base_url': p['base_url'], 'models': p['models'],
             'key_hint': '••••' + p['api_key'][-4:] if len(p['api_key']) >= 8 else '••••' if p['api_key'] else ''}
            for name, p in providers().items()]
