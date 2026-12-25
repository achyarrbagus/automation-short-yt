#!/usr/bin/env python3
"""Agent accounts (Codex and Claude): ordered logins that the runner falls back through when one hits its usage limit.

Accounts live in the studio database (credentials/studio.db); Codex logins keep their auth.json in
credentials/agents/codex/<name>/, used as CODEX_HOME. Claude accounts hold an OAuth token; the implicit
'env' account stands for the token or API key already in the environment and always comes last.
Limits are stored apart from the accounts so the implicit account can be limited too.
"""
import json
import os
import shutil
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import store

ROOT = store.ROOT
AGENTS = ('codex', 'claude')
ENV_ACCOUNT = 'env'
CODEX_DIR = ROOT / 'credentials' / 'agents' / 'codex'
ZONE = ZoneInfo(os.environ.get('AUTOMATION_TIMEZONE', 'Asia/Jakarta'))
# Removed from the child environment when running a saved Claude account, so they cannot override its token.
CLAUDE_STRIP = ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL')


def _check_agent(agent):
    if agent not in AGENTS:
        raise ValueError(f'Agent tidak dikenal: {agent}')


def _check_name(name):
    if not store.NAME.match(name or ''):
        raise ValueError('Nama akun: huruf kecil, angka dan tanda hubung')
    if name == ENV_ACCOUNT:
        raise ValueError(f'Nama "{ENV_ACCOUNT}" dipakai akun dari .env')


def codex_home(name):
    _check_name(name)
    return CODEX_DIR / name


def _hint(token):
    return '••••' + token[-4:] if len(token) >= 8 else '••••' if token else ''


def _until(text, now):
    """Stored limit end, or None once it has passed."""
    until = datetime.fromisoformat(text)
    return until if until > now else None


def list_accounts(agent, now=None):
    """Accounts in fallback order, with the current limit state; server side only (includes tokens)."""
    _check_agent(agent)
    now = now or datetime.now(ZONE)
    with store.connect() as con:
        rows = con.execute('SELECT name, data FROM accounts WHERE agent = ?', (agent,)).fetchall()
        limits = {name: (until, error) for name, until, error in
                  con.execute('SELECT name, until, error FROM account_limits WHERE agent = ?', (agent,))}
    saved = sorted(((name, json.loads(data)) for name, data in rows), key=lambda row: row[1].get('position', 0))
    out = [{'name': name, 'label': data.get('label') or name, 'implicit': False, 'token': data.get('token', '')}
           for name, data in saved]
    if agent == 'claude':
        env = store.environ()
        if env.get('CLAUDE_CODE_OAUTH_TOKEN') or env.get('ANTHROPIC_API_KEY'):
            out.append({'name': ENV_ACCOUNT, 'label': 'dari .env', 'implicit': True, 'token': ''})
    for account in out:
        until, error = limits.get(account['name'], (None, ''))
        account['limited_until'] = _until(until, now) if until else None
        account['last_error'] = error
        if agent != 'claude' or account['implicit']:
            del account['token']
    return out


def save_account(agent, name, label='', token=''):
    """Create or update a saved account; new ones go last. An empty token keeps the saved one."""
    _check_agent(agent)
    _check_name(name)
    label = (label or '').strip()[:60]
    token = (token or '').strip()
    if agent == 'codex' and not (codex_home(name) / 'auth.json').is_file():
        raise ValueError('Login Codex untuk akun ini belum selesai')
    with store.connect(write=True) as con:
        row = con.execute('SELECT data FROM accounts WHERE agent = ? AND name = ?', (agent, name)).fetchone()
        old = json.loads(row[0]) if row else None
        if agent == 'claude' and not token and not (old and old.get('token')):
            raise ValueError('Token Claude wajib diisi')
        if old:
            position = old.get('position', 0)
        else:
            position = con.execute('SELECT COALESCE(MAX(json_extract(data, "$.position")), -1) + 1 '
                                   'FROM accounts WHERE agent = ?', (agent,)).fetchone()[0]
        record = {'label': label or (old or {}).get('label') or name, 'position': position}
        if agent == 'claude':
            record['token'] = token or old['token']
        con.execute('INSERT INTO accounts (agent, name, data) VALUES (?, ?, ?) '
                    'ON CONFLICT(agent, name) DO UPDATE SET data = excluded.data',
                    (agent, name, json.dumps(record, ensure_ascii=False)))


def delete_account(agent, name):
    _check_agent(agent)
    _check_name(name)
    with store.connect(write=True) as con:
        con.execute('DELETE FROM accounts WHERE agent = ? AND name = ?', (agent, name))
        con.execute('DELETE FROM account_limits WHERE agent = ? AND name = ?', (agent, name))
    if agent == 'codex':
        shutil.rmtree(codex_home(name), ignore_errors=True)


def reorder(agent, names):
    """Set the order of the saved accounts; names must be exactly the saved ones."""
    _check_agent(agent)
    with store.connect(write=True) as con:
        saved = {name: json.loads(data) for name, data in
                 con.execute('SELECT name, data FROM accounts WHERE agent = ?', (agent,))}
        if len(names) != len(set(names)) or set(names) != set(saved):
            raise ValueError('Urutan harus memuat semua akun tersimpan')
        for position, name in enumerate(names):
            saved[name]['position'] = position
            con.execute('UPDATE accounts SET data = ? WHERE agent = ? AND name = ?',
                        (json.dumps(saved[name], ensure_ascii=False), agent, name))


def mark_limited(agent, name, until, error):
    _check_agent(agent)
    with store.connect(write=True) as con:
        con.execute('INSERT INTO account_limits (agent, name, until, error) VALUES (?, ?, ?, ?) '
                    'ON CONFLICT(agent, name) DO UPDATE SET until = excluded.until, error = excluded.error',
                    (agent, name, until.isoformat(), error[:500]))


def clear_limit(agent, name):
    _check_agent(agent)
    with store.connect(write=True) as con:
        con.execute('DELETE FROM account_limits WHERE agent = ? AND name = ?', (agent, name))


def pick(agent, exclude=frozenset(), now=None):
    """First account in order that is not limited and not excluded, or None."""
    for account in list_accounts(agent, now):
        if account['name'] not in exclude and not account['limited_until']:
            return account
    return None


def earliest_reset(agent, now=None):
    """When the first limited account frees up, or None when none is limited."""
    times = [a['limited_until'] for a in list_accounts(agent, now) if a['limited_until']]
    return min(times) if times else None


def account_env(agent, account):
    """Overrides for the child environment; a None value means remove the key."""
    _check_agent(agent)
    if agent == 'codex':
        return {'CODEX_HOME': str(codex_home(account['name']))}
    if account.get('implicit'):
        return {}
    return {'CLAUDE_CODE_OAUTH_TOKEN': account['token'], **dict.fromkeys(CLAUDE_STRIP)}


def describe(now=None):
    """Accounts for the UI; tokens never leave the server, only a short hint."""
    out = {}
    for agent in AGENTS:
        rows = []
        for account in list_accounts(agent, now):
            token = account.pop('token', '')
            until = account['limited_until']
            rows.append({**account, 'hint': _hint(token),
                         'limited_until': until.astimezone(ZONE).strftime('%H:%M') if until else None})
        out[agent] = rows
    return out
