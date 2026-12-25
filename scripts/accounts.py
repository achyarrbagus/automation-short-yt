#!/usr/bin/env python3
"""Agent accounts (Codex, Claude and Devin): ordered logins that the runner falls back through when one hits its usage limit.

Accounts live in the studio database (credentials/studio.db); Codex logins keep their auth.json in
credentials/agents/codex/<name>/, used as CODEX_HOME. Claude accounts hold an OAuth token; the implicit
'env' account stands for the token or API key already in the environment and always comes last.
Limits are stored apart from the accounts so the implicit account can be limited too.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import store

ROOT = store.ROOT
AGENTS = ('codex', 'claude', 'devin')
ENV_ACCOUNT = 'env'
CODEX_DIR = ROOT / 'credentials' / 'agents' / 'codex'
DEVIN_DIR = ROOT / 'credentials' / 'agents' / 'devin'  # used as XDG_DATA_HOME
ZONE = ZoneInfo(os.environ.get('AUTOMATION_TIMEZONE', 'Asia/Jakarta'))
# Removed from the child environment when running a saved Claude account, so neither another credential nor a
# gateway's model mapping can override its subscription token.
CLAUDE_STRIP = ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL',
                'ANTHROPIC_DEFAULT_OPUS_MODEL', 'ANTHROPIC_DEFAULT_SONNET_MODEL', 'ANTHROPIC_DEFAULT_HAIKU_MODEL',
                'ANTHROPIC_MODEL', 'ANTHROPIC_SMALL_FAST_MODEL', 'CLAUDE_CODE_SUBAGENT_MODEL')
MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'Mei', 'Jun', 'Jul', 'Agu', 'Sep', 'Okt', 'Nov', 'Des')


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


def devin_home(name):
    _check_name(name)
    return DEVIN_DIR / name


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
        if env.get('CLAUDE_CODE_OAUTH_TOKEN') or env.get('ANTHROPIC_API_KEY') or env.get('ANTHROPIC_AUTH_TOKEN'):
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
    if agent == 'devin' and not (devin_home(name) / 'devin' / 'credentials.toml').is_file():
        raise ValueError('Login Devin untuk akun ini belum selesai')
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
    elif agent == 'devin':
        shutil.rmtree(devin_home(name), ignore_errors=True)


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
    if agent == 'devin':
        return {'XDG_DATA_HOME': str(devin_home(account['name']))}
    if account.get('implicit'):
        return {}
    return {'CLAUDE_CODE_OAUTH_TOKEN': account['token'], **dict.fromkeys(CLAUDE_STRIP)}


def _clock(until, now):
    """Limit end for display: HH:MM today, with the date ("26 Des 13:00") on any other day."""
    until = until.astimezone(ZONE)
    if until.date() == now.astimezone(ZONE).date():
        return until.strftime('%H:%M')
    return f'{until.day} {MONTHS[until.month - 1]} {until.strftime("%H:%M")}'


def describe(now=None):
    """Accounts for the UI; tokens never leave the server, only a short hint.

    limited_until is the display string; limited_until_iso is the full timestamp, for sorting.
    """
    now = now or datetime.now(ZONE)
    out = {}
    for agent in AGENTS:
        rows = []
        for account in list_accounts(agent, now):
            token = account.pop('token', '')
            until = account['limited_until']
            rows.append({**account, 'hint': _hint(token),
                         'limited_until': _clock(until, now) if until else None,
                         'limited_until_iso': until.astimezone(ZONE).isoformat() if until else None})
        out[agent] = rows
    return out


TAIL = 4000
DEFAULT_RESET = timedelta(hours=5)
# Each pattern was written against these messages (no real logs were available to confirm them):
#   codex:  "You've hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), or try again in 2 hours 13 minutes."
#   claude: "You've hit your limit \u00b7 resets 5pm (Asia/Jakarta)"
#           "You've hit your weekly limit", "5-hour limit reached \u2219 resets 3pm"
#           "Claude usage limit reached. Your limit will reset at 9am"
#           "Claude AI usage limit reached|1767240000"
#   devin:  no real output seen yet; guessed from "You are out of ACUs", "out of credits", "Usage limit reached",
#           "quota exceeded". The reset is always the 5-hour default.
LIMIT_PATTERNS = {
    'codex': re.compile(r"hit your usage limit|usage limit.{0,80}try again in", re.I | re.S),
    'claude': re.compile(r"hit your (?:\w+ )?limit|limit reached\s*[\u00b7\u2219\u2022]\s*resets|usage limit reached",
                         re.I),
    'devin': re.compile(r"out of (?:acus?|credits)|insufficient (?:acus?|credits)|usage limit reached|quota exceeded",
                        re.I),
}
_TRY_AGAIN = re.compile(r'try again in ([^.\n]*)', re.I)
_DURATION = re.compile(r'(\d+)\s*(day|hour|hr|minute|min|second|sec)', re.I)
_UNIT_SECONDS = {'day': 86400, 'hour': 3600, 'hr': 3600, 'minute': 60, 'min': 60, 'second': 1, 'sec': 1}
_EPOCH = re.compile(r'\|(\d{9,11})\b')
_CLOCK = re.compile(r'resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)(?:\s*\(([\w/+-]+)\))?', re.I)


def _reset_time(agent, text, now):
    """Reset moment named in the message, or None when it cannot be read."""
    if agent == 'codex':
        matches = _TRY_AGAIN.findall(text)  # the last message is the current one
        parts = _DURATION.findall(matches[-1]) if matches else []
        if parts:
            return now + timedelta(seconds=sum(int(n) * _UNIT_SECONDS[u.lower()] for n, u in parts))
        return None
    m = _EPOCH.search(text)
    if m:
        return datetime.fromtimestamp(int(m.group(1)), ZONE)
    m = _CLOCK.search(text)
    if m:
        hour = int(m.group(1)) % 12 + (12 if m.group(3).lower() == 'pm' else 0)
        try:
            zone = ZoneInfo(m.group(4)) if m.group(4) else ZONE
        except Exception:
            zone = ZONE
        local = now.astimezone(zone)
        reset = local.replace(hour=hour, minute=int(m.group(2) or 0), second=0, microsecond=0)
        if reset <= local:
            reset += timedelta(days=1)
        return reset.astimezone(ZONE)
    return None


def detect_limit(agent, text, now):
    """Reset time (aware, in ZONE) if the tail of an attempt's output is a usage-limit message, else None."""
    tail = (text or '')[-TAIL:]
    pattern = LIMIT_PATTERNS.get(agent)
    if not pattern or not pattern.search(tail):
        return None
    try:
        reset = _reset_time(agent, tail, now)
    except (ValueError, OverflowError, OSError):  # e.g. "resets 5:99pm"; a raise would abort the fallback
        reset = None
    return reset or now + DEFAULT_RESET


def _limit_line(agent, text):
    """Short excerpt of the line holding the limit message, kept as the account's last error."""
    tail = (text or '')[-TAIL:]
    m = LIMIT_PATTERNS[agent].search(tail)
    start = tail.rfind('\n', 0, m.start()) + 1
    end = tail.find('\n', m.end())
    return tail[start:end if end >= 0 else None].strip()[:200]


class AllLimited(Exception):
    """Every account of the agent is at its usage limit."""


def run_with_fallback(agent, attempt, note, now=lambda: datetime.now(ZONE)):
    """Run attempt(account, env_overrides) through the agent's accounts until one finishes without a limit.

    attempt returns (exit code, output of that attempt). With no accounts it runs once as attempt(None, {}).
    A non-limit failure returns its code without switching; AllLimited is raised when none is left.
    """
    if not list_accounts(agent, now()):
        return attempt(None, {})[0]
    tried = set()
    while (account := pick(agent, exclude=tried, now=now())):
        name = account['name']
        tried.add(name)
        note(f'Account: {name}')
        code, output = attempt(account, account_env(agent, account))
        if code == 0:
            return 0
        until = detect_limit(agent, output, now())
        if not until:
            return code
        mark_limited(agent, name, until, _limit_line(agent, output))
        note(f'Akun {name} kena limit sampai {until.strftime("%H:%M")}, ganti ke akun berikutnya')
    reset = earliest_reset(agent, now())
    raise AllLimited(f'Semua akun {agent} kena limit'
                     + (f'; paling cepat reset {reset.astimezone(ZONE).strftime("%H:%M")}' if reset else ''))


def login_codex(name, label='', codex='codex'):
    """Device login for a new Codex account; the codex output (URL and code) goes to our stdout for the UI job log."""
    home = codex_home(name)
    with store.connect() as con:
        if con.execute('SELECT 1 FROM accounts WHERE agent = ? AND name = ?', ('codex', name)).fetchone():
            raise ValueError('Akun sudah ada')
    shutil.rmtree(home, ignore_errors=True)  # leftovers of a crashed login
    home.mkdir(parents=True)
    sys.stdout.flush()
    try:
        code = subprocess.run([codex, 'login', '--device-auth'], env={**os.environ, 'CODEX_HOME': str(home)}).returncode
        if code == 0 and (home / 'auth.json').is_file():
            save_account('codex', name, label)
            return 0
    except BaseException:
        shutil.rmtree(home, ignore_errors=True)
        raise
    shutil.rmtree(home, ignore_errors=True)
    return code or 1


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='command', required=True)
    login = sub.add_parser('login-codex', help='sign in a new Codex account with device auth')
    login.add_argument('--name', required=True)
    login.add_argument('--label', default='')
    args = p.parse_args()
    try:
        return login_codex(args.name, args.label)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
