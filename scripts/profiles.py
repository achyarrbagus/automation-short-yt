#!/usr/bin/env python3
"""Channel profiles: one row per YouTube channel in the app database (store.py).

A profile holds the channel ID, its niche (topic and extra brief for the production
prompt), upload metadata, publication slots and the daily schedule. Tokens stay in
credentials/ and outputs in outputs/<name>/ unless the profile overrides them.

    python3 scripts/profiles.py                      list profiles and token status
    python3 scripts/profiles.py export <name>        print one profile as JSON
    python3 scripts/profiles.py import <file.json>   create or replace profile <file stem>
"""
import json
import re
import sys
from pathlib import Path

import store

ROOT = store.ROOT
CREDENTIALS = ROOT / 'credentials'
NAME = store.NAME
DEFAULTS = {
    'label': '',
    'channel_id': '',
    'topic': 'recent, verified technology or AI news',
    'language': 'Indonesian',
    'brief': '',
    'category_id': '28',
    'language_code': 'id',
    'elevenlabs_voice_id': '',
    'slots': ['12:00', '16:00', '19:00'],
    'auto': False,
    'hour': 8,
    'minute': 0,
    'tiktok': None,
    'instagram': None,
}


def names():
    with store.connect() as con:
        return [row[0] for row in con.execute('SELECT name FROM profiles ORDER BY name')]


def check_name(name):
    if not NAME.match(name or ''):
        raise ValueError(f'Invalid profile name {name!r}; use lowercase letters, digits and hyphens')
    return name


def raw(name):
    with store.connect() as con:
        row = con.execute('SELECT data FROM profiles WHERE name = ?', (check_name(name),)).fetchone()
    if not row:
        raise ValueError(f'Profile {name!r} not found; available: {", ".join(names()) or "none"}')
    return json.loads(row[0])


def resolve(name, data):
    data = {**DEFAULTS, **data}
    if len(data['slots']) != 3 or not all(re.match(r'^\d{2}:\d{2}$', s) for s in data['slots']):
        raise ValueError(f'Profile {name!r}: slots must be three "HH:MM" times')
    if not (0 <= int(data['hour']) <= 23 and 0 <= int(data['minute']) <= 59):
        raise ValueError(f'Profile {name!r}: invalid hour or minute')
    data['name'] = name
    data['label'] = data['label'] or name
    # Optional overrides keep the original single-channel files in place.
    data['token'] = CREDENTIALS / data.get('token_file', f'youtube-token-{name}.json')
    data['oauth_client'] = CREDENTIALS / data.get('oauth_client_file', 'youtube-oauth.json')
    data['outputs'] = ROOT / data.get('outputs_dir', f'outputs/{name}')
    return data


def load(name):
    return resolve(name, raw(name))


def create(name, data):
    resolve(check_name(name), data)
    with store.connect(write=True) as con:
        try:
            con.execute('INSERT INTO profiles (name, data) VALUES (?, ?)', (name, json.dumps(data, ensure_ascii=False)))
        except store.sqlite3.IntegrityError:
            raise ValueError(f'Profile {name} sudah ada')


def update(name, **fields):
    """Merge fields into one profile inside a single transaction."""
    with store.connect(write=True) as con:
        row = con.execute('SELECT data FROM profiles WHERE name = ?', (check_name(name),)).fetchone()
        if not row:
            raise ValueError(f'Profile {name!r} not found')
        data = {**json.loads(row[0]), **fields}
        resolve(name, data)
        con.execute('UPDATE profiles SET data = ? WHERE name = ?', (json.dumps(data, ensure_ascii=False), name))


def replace(name, data):
    resolve(check_name(name), data)
    with store.connect(write=True) as con:
        con.execute('INSERT INTO profiles (name, data) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET data = excluded.data',
                    (name, json.dumps(data, ensure_ascii=False)))


def delete(name):
    with store.connect(write=True) as con:
        con.execute('DELETE FROM profiles WHERE name = ?', (check_name(name),))


def save_channel(name, channel_id, label):
    """Record the channel ID (and a label if missing) after the first authorization."""
    update(name, channel_id=channel_id, label=raw(name).get('label') or label)


def all_profiles():
    with store.connect() as con:
        rows = con.execute('SELECT name, data FROM profiles ORDER BY name').fetchall()
    return [resolve(name, json.loads(data)) for name, data in rows]


def owner(file):
    """Name of the profile whose outputs contain file; the deepest folder wins over a legacy root."""
    file = Path(file).resolve()
    found = [(len(p['outputs'].resolve().parts), p['name']) for p in all_profiles()
             if file.is_relative_to(p['outputs'].resolve())]
    return max(found)[1] if found else None


if __name__ == '__main__':
    if sys.argv[1:2] == ['export'] and len(sys.argv) == 3:
        print(json.dumps(raw(sys.argv[2]), ensure_ascii=False, indent=2))
    elif sys.argv[1:2] == ['import'] and len(sys.argv) == 3:
        file = Path(sys.argv[2])
        replace(file.stem, json.loads(file.read_text(encoding='utf-8')))
        print(f'Profile {file.stem} saved')
    elif len(sys.argv) == 1:
        for p in all_profiles():
            print(f"{p['name']}: {p['label']} {p['channel_id'] or '(not authorized)'} auto={p['auto']} "
                  f"{p['hour']:02d}:{p['minute']:02d} token={'ok' if p['token'].exists() else 'missing'}")
    else:
        raise SystemExit(__doc__)
