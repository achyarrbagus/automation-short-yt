#!/usr/bin/env python3
"""Provider order: which agent or custom provider production uses first, and where it goes when one is limited.

The order is the setting PROVIDER_ORDER, a JSON list of {"kind": "agent"|"provider", "name", "model"} (model empty
= default). Codex, Claude and Devin keep their own account fallback and limit marks; opencode, custom providers and
a Codex run without saved accounts get one mark each in account_limits (see limit_key). The run moves to the next
row only when the current one ends on a recognised limit message.
"""
import json
import re
from datetime import datetime

import accounts
import store
from accounts import AllLimited, ZONE

AGENT_NAMES = ('codex', 'claude', 'devin', 'opencode')
KEY = 'PROVIDER_ORDER'
# Generic API limit messages, for custom providers and opencode, on top of the CLI's own patterns. Written against:
#   "HTTP 429 Too Many Requests", "Error code: 429", "Error: rate limit exceeded", "Rate limit reached for requests"
#   "insufficient credits" / "Insufficient balance" / "insufficient_quota" style "insufficient quota"
#   "You exceeded your current quota" is not matched; "quota exceeded" is
#   A bare 429 ("rendered 429 frames") is not matched; it needs HTTP context.
#   Anthropic: "Your credit balance is too low to access the Anthropic API"
GENERIC_LIMIT = re.compile(r'(?:http|status|error|code)\W{0,3}429\b|\b429\W{0,3}too many requests|rate limit|insufficient (?:credits|balance|quota)|quota exceeded'
                           r'|credit balance is too low', re.I)
READY, LIMITED, UNUSABLE = 'siap', 'limit', 'tidak bisa dipakai'


def default_order():
    """[AUTOMATION_AGENT or codex], then Devin when that agent is Codex or Claude."""
    agent = store.setting('AUTOMATION_AGENT', 'codex')
    if agent not in AGENT_NAMES:
        agent = 'codex'
    rows = [{'kind': 'agent', 'name': agent, 'model': ''}]
    if agent in ('codex', 'claude'):
        rows.append({'kind': 'agent', 'name': 'devin', 'model': ''})
    return rows


def _saved():
    with store.connect() as con:
        found = con.execute('SELECT value FROM settings WHERE key = ?', (KEY,)).fetchone()
    return found[0] if found else None


def load():
    """(rows, used_default): the saved order without deleted custom providers; the default order when nothing is
    saved, and also, with used_default True, when the saved order is empty once those are dropped."""
    text = _saved()
    if text is None:
        return default_order(), False
    try:
        saved = json.loads(text)
    except ValueError:
        saved = []
    if not isinstance(saved, list):  # hand-edited or corrupt value: as if nothing were saved
        return default_order(), False
    known = store.providers()
    rows = [{'kind': r['kind'], 'name': r['name'], 'model': r.get('model') or ''}
            for r in saved if isinstance(r, dict) and
            ((r.get('kind') == 'agent' and r.get('name') in AGENT_NAMES) or
             (r.get('kind') == 'provider' and r.get('name') in known))]
    return (rows, False) if rows else (default_order(), True)


def save(rows):
    """Validate and store the order; returns the normalised rows."""
    if not isinstance(rows, list) or not rows:
        raise ValueError('Urutan provider kosong')
    known = store.providers()
    out, seen = [], set()
    for row in rows:
        row = row if isinstance(row, dict) else {}
        kind, name = row.get('kind'), str(row.get('name') or '')
        model = str(row.get('model') or '').strip()
        if not ((kind == 'agent' and name in AGENT_NAMES) or (kind == 'provider' and name in known)):
            raise ValueError(f'Provider tidak dikenal: {name}')
        if (kind, name) in seen:
            raise ValueError(f'Provider ganda: {name}')
        seen.add((kind, name))
        if model and not store.MODEL.match(model):
            raise ValueError('Nama model tidak valid')
        if kind == 'provider' and model and model not in known[name]['models']:
            raise ValueError(f'Model tidak terdaftar di provider {name}')
        out.append({'kind': kind, 'name': name, 'model': model})
    with store.connect(write=True) as con:
        con.execute('INSERT INTO settings (key, value) VALUES (?, ?) '
                    'ON CONFLICT(key) DO UPDATE SET value = excluded.value', (KEY, json.dumps(out)))
    return out


def label(row):
    return f'{row["name"]} ({row["model"] or "default"})'


def _own_limits(row):
    """Opencode and custom provider rows: the CLI's account fallback does not apply, so each gets one mark."""
    return row['kind'] == 'provider' or row['name'] == 'opencode'


def limit_key(row):
    """The row's own account_limits key, or None when its accounts carry the marks."""
    if row['kind'] == 'provider':
        return 'provider', row['name']
    if row['name'] == 'opencode':
        return 'opencode', 'default'
    if row['name'] == 'codex' and not accounts.list_accounts('codex'):
        return 'codex', accounts.HOST_ACCOUNT
    return None


def _mark_until(key, now):
    with store.connect() as con:
        found = con.execute('SELECT until FROM account_limits WHERE agent = ? AND name = ?', key).fetchone()
    return accounts._until(found[0], now) if found else None


def _state(row, now):
    """(state, reason, until datetime or None)."""
    if row['kind'] == 'provider' and row['name'] not in store.providers():
        return UNUSABLE, 'provider tidak ditemukan', None
    key = limit_key(row)
    if key:
        until = _mark_until(key, now)
        return (LIMITED, '', until) if until else (READY, '', None)
    found = accounts.list_accounts(row['name'], now)
    if not found:
        return UNUSABLE, f'belum ada akun {row["name"].capitalize()}', None
    if any(not a['limited_until'] for a in found):
        return READY, '', None
    return LIMITED, '', min(a['limited_until'] for a in found)


def status(row, now):
    state, reason, until = _state(row, now)
    return {'state': state, 'reason': reason, 'until': accounts._clock(until, now) if until else None,
            'until_iso': until.astimezone(ZONE).isoformat() if until else None}


def _generic_line(text):
    tail = (text or '')[-accounts.TAIL:]
    m = GENERIC_LIMIT.search(tail)
    start = tail.rfind('\n', 0, m.start()) + 1
    end = tail.find('\n', m.end())
    return tail[start:end if end >= 0 else None].strip()[:200]


def detect(row, agent, text, now):
    """Reset time when the tail of an attempt run by agent (the CLI) is a limit message, else None.

    Opencode and custom provider rows also match the generic API patterns."""
    until = accounts.detect_limit(agent, text, now)
    if until or not _own_limits(row):
        return until
    tail = (text or '')[-accounts.TAIL:]
    if not GENERIC_LIMIT.search(tail):
        return None
    try:
        reset = accounts._reset_time(agent, tail, now)
    except (ValueError, OverflowError, OSError):
        reset = None
    return reset or now + accounts.DEFAULT_RESET


def mark(row, until, error):
    key = limit_key(row)
    if not key:
        raise ValueError(f'{row["name"]} memakai limit per akun')
    with store.connect(write=True) as con:
        con.execute('INSERT INTO account_limits (agent, name, until, error) VALUES (?, ?, ?, ?) '
                    'ON CONFLICT(agent, name) DO UPDATE SET until = excluded.until, error = excluded.error',
                    (*key, until.isoformat(), (error or '')[:500]))


def clear(kind, name):
    """Lift the mark of opencode or a custom provider; agent accounts keep their own reset."""
    if kind == 'provider':
        key = ('provider', name)
    elif kind == 'agent' and name == 'opencode':
        key = ('opencode', 'default')
    else:
        raise ValueError('Reset limit hanya untuk opencode dan provider custom')
    with store.connect(write=True) as con:
        con.execute('DELETE FROM account_limits WHERE agent = ? AND name = ?', key)


def run_single(row, agent, attempt, now=lambda: datetime.now(ZONE)):
    """One attempt for a row without accounts (opencode, custom provider); a limit marks the row and raises."""
    code, output = attempt(None, {})
    if code and (until := detect(row, agent, output, now())):
        line = accounts._limit_line(agent, output) if accounts.detect_limit(agent, output, now()) else \
            _generic_line(output)
        mark(row, until, line)
        raise AllLimited(f'{row["name"]} kena limit')
    return code


def _switch_line(row, to):
    who = row['name'] if _own_limits(row) else f'Semua akun {row["name"]}'
    return f'{who} kena limit, pindah ke {label(to)}'


def run_order(rows, run_row, note, now=lambda: datetime.now(ZONE)):
    """Run the first usable row; move to the next one only when run_row raises AllLimited.

    Returns (row that ran last, exit code). Raises AllLimited when no row is left."""
    limited_from = None
    for row in rows:
        state, reason, until = _state(row, now())
        if state != READY:
            note(f'Lewati {label(row)}: {reason or "limit sampai " + accounts._clock(until, now())}')
            continue
        if limited_from:
            note(_switch_line(limited_from, row))
        try:
            return row, run_row(row)
        except AllLimited:
            limited_from = row
    times = [until for row in rows if (until := _state(row, now())[2])]
    if times:
        raise AllLimited(f'Semua provider kena limit; paling cepat reset {accounts._clock(min(times), now())}')
    raise AllLimited('Tidak ada provider yang bisa dipakai')


def describe(now=None):
    """The order with each row's status, for the UI."""
    now = now or datetime.now(ZONE)
    rows, used_default = load()
    out = [{**row, **status(row, now), 'label': label(row)} for row in rows]
    first = next((r['label'] for r in out if r['state'] == READY), None)
    return {'rows': out, 'first': first, 'default': used_default}
