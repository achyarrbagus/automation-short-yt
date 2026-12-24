#!/usr/bin/env python3
"""TikTok for one channel profile: desktop login and sending a validated video to the creator's inbox as a draft.

Drafts need no TikTok audit; the creator adds the caption and publishes in the TikTok app.
App credentials come from TIKTOK_CLIENT_KEY and TIKTOK_CLIENT_SECRET (app settings, else .env). Register the
redirect URI http://127.0.0.1:<TIKTOK_REDIRECT_PORT, default 3455>/callback/ for the app.
"""
import argparse
import fcntl
import hashlib
import json
import math
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import profiles
import store
from validate_video import validate

API = 'https://open.tiktokapis.com/v2'
AUTHORIZE = 'https://www.tiktok.com/v2/auth/authorize/'
SCOPES = 'user.info.basic,video.upload'
STATE_FILE = 'tiktok-upload-state.json'
SINGLE_CHUNK_MAX = 64 * 1024 * 1024
CHUNK = 10 * 1024 * 1024


def env(key, default=''):
    return store.setting(key, default)


def app():
    key, secret = env('TIKTOK_CLIENT_KEY'), env('TIKTOK_CLIENT_SECRET')
    if not key or not secret:
        raise SystemExit('TIKTOK_CLIENT_KEY and TIKTOK_CLIENT_SECRET are required (app settings or .env)')
    return key, secret


def redirect_uri():
    return f'http://127.0.0.1:{int(env("TIKTOK_REDIRECT_PORT", "3455"))}/callback/'


def token_path(profile):
    return profiles.CREDENTIALS / f'tiktok-token-{profile["name"]}.json'


def request(method, url, data=None, token=None, form=False):
    headers = {}
    body = None
    if token:
        headers['Authorization'] = f'Bearer {token}'
    if form:
        headers['Content-Type'] = 'application/x-www-form-urlencoded'
        body = urllib.parse.urlencode(data).encode()
    elif data is not None:
        headers['Content-Type'] = 'application/json; charset=UTF-8'
        body = json.dumps(data).encode()
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            result = json.loads(response.read() or b'{}')
    except urllib.error.HTTPError as error:
        try:
            result = json.loads(error.read() or b'{}')
        except json.JSONDecodeError:
            raise SystemExit(f'TikTok HTTP {error.code}')
    err = result.get('error')
    if isinstance(err, dict) and err.get('code') not in (None, 'ok'):
        raise SystemExit(f'TikTok error {err.get("code")}: {err.get("message")} (log_id {err.get("log_id")})')
    if isinstance(err, str):
        raise SystemExit(f'TikTok error {err}: {result.get("error_description")} (log_id {result.get("log_id")})')
    return result


def save_token(path, token):
    now = time.time()
    token['expires_at'] = now + int(token.get('expires_in', 0))
    token['refresh_expires_at'] = now + int(token.get('refresh_expires_in', 0))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.touch(mode=0o600, exist_ok=True)
    tmp.chmod(0o600)
    tmp.write_text(json.dumps(token), encoding='utf-8')
    os.replace(tmp, path)


@contextmanager
def locked(path):
    # Refresh tokens rotate: two processes refreshing at once would log the profile out.
    lock = path.with_suffix('.lock')
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open('w') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def access_token(profile):
    path = token_path(profile)
    if not path.exists():
        raise SystemExit(f'TikTok not authorized for {profile["name"]}; log in first')
    with locked(path):
        token = json.loads(path.read_text(encoding='utf-8'))
        if token['expires_at'] - time.time() > 300:
            return token
        if token['refresh_expires_at'] <= time.time():
            raise SystemExit(f'TikTok login for {profile["name"]} expired; log in again')
        key, secret = app()
        fresh = request('POST', f'{API}/oauth/token/', {'client_key': key, 'client_secret': secret,
                        'grant_type': 'refresh_token', 'refresh_token': token['refresh_token']}, form=True)
        save_token(path, fresh)
        return fresh


def user_info(token):
    url = f'{API}/user/info/?fields=open_id,display_name'
    return request('GET', url, token=token)['data']['user']


def authorize(profile):
    key, secret = app()
    verifier = secrets.token_urlsafe(64)[:96]
    state = secrets.token_urlsafe(24)
    uri = redirect_uri()
    url = AUTHORIZE + '?' + urllib.parse.urlencode({
        'client_key': key, 'response_type': 'code', 'scope': SCOPES, 'redirect_uri': uri, 'state': state,
        # TikTok desktop PKCE uses the hex SHA256 digest, not base64url.
        'code_challenge': hashlib.sha256(verifier.encode()).hexdigest(), 'code_challenge_method': 'S256'})
    received = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if self.path.startswith('/callback/') and query.get('state', [''])[0] == state:
                received.update({k: v[0] for k, v in query.items()})
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.end_headers()
            self.wfile.write(b'TikTok login selesai; tab ini boleh ditutup.' if received.get('code')
                             else b'Login TikTok gagal atau dibatalkan.')

    server = HTTPServer((env('OAUTH_BIND_ADDR', '127.0.0.1'), urllib.parse.urlparse(uri).port), Callback)
    server.timeout = 5
    print('Please visit this URL to authorize TikTok:', url, flush=True)
    if not env('OAUTH_NO_BROWSER'):
        webbrowser.open(url)
    deadline = time.time() + 300
    while not received and time.time() < deadline:
        server.handle_request()
    server.server_close()
    if not received.get('code'):
        raise SystemExit(f'TikTok login not completed: {received.get("error_description") or received.get("error") or "timeout"}')
    token = request('POST', f'{API}/oauth/token/', {'client_key': key, 'client_secret': secret,
                    'code': received['code'], 'grant_type': 'authorization_code', 'redirect_uri': uri,
                    'code_verifier': verifier}, form=True)
    if 'video.upload' not in token.get('scope', ''):
        raise SystemExit('Permission video.upload was not granted; token was not saved.')
    user = user_info(token['access_token'])
    print('Authorized TikTok account:', user.get('display_name', ''), user['open_id'])
    expected = (profile.get('tiktok') or {}).get('open_id')
    if expected and user['open_id'] != expected:
        raise SystemExit('TikTok account does not match this profile; token was not saved.')
    save_token(token_path(profile), token)
    linked = profiles.raw(profile['name']).get('tiktok') or {}
    profiles.update(profile['name'], tiktok={**linked, 'open_id': user['open_id'],
                                             'label': linked.get('label') or user.get('display_name', '')})
    print(f'Token saved locally in credentials/{token_path(profile).name}')


def upload_draft(profile, manifest):
    expected = (profile.get('tiktok') or {}).get('open_id')
    if not expected:
        raise SystemExit(f'Profile {profile["name"]} has no TikTok account; log in first')
    if profiles.owner(manifest) != profile['name']:
        raise SystemExit(f'Manifest is not inside the outputs of profile {profile["name"]}')
    data = validate(manifest)
    video = (manifest.parent / data['video']).resolve()
    state = manifest.with_name(STATE_FILE)
    if state.exists():
        raise SystemExit('TikTok upload state already exists; inspect it before retrying to avoid duplicate drafts.')
    token = access_token(profile)['access_token']
    if user_info(token)['open_id'] != expected:
        raise SystemExit('Authorized TikTok account does not match this profile')
    size = video.stat().st_size
    chunk = size if size <= SINGLE_CHUNK_MAX else CHUNK
    count = 1 if chunk == size else size // chunk  # trailing bytes join the final chunk
    try:
        with state.open('x', encoding='utf-8') as marker:
            json.dump({'status': 'upload_started', 'publish_id': None}, marker)
    except FileExistsError:
        raise SystemExit('TikTok upload already started; inspect upload state before retrying.')
    try:
        init = request('POST', f'{API}/post/publish/inbox/video/init/', {'source_info': {
            'source': 'FILE_UPLOAD', 'video_size': size, 'chunk_size': chunk, 'total_chunk_count': count}}, token=token)['data']
    except SystemExit:
        state.unlink()  # init failed, so no draft exists and a retry is safe
        raise
    state.write_text(json.dumps({'status': 'upload_started', 'publish_id': init['publish_id']}), encoding='utf-8')
    with video.open('rb') as f:
        for i in range(count):
            start = i * chunk
            end = size - 1 if i == count - 1 else start + chunk - 1
            f.seek(start)
            body = f.read(end - start + 1)
            req = urllib.request.Request(init['upload_url'], data=body, method='PUT', headers={
                'Content-Type': 'video/mp4', 'Content-Length': str(len(body)),
                'Content-Range': f'bytes {start}-{end}/{size}'})
            with urllib.request.urlopen(req, timeout=600) as response:
                if response.status not in (201, 206):
                    raise SystemExit(f'TikTok chunk upload returned HTTP {response.status}')
    status = None
    for _ in range(20):
        status = request('POST', f'{API}/post/publish/status/fetch/', {'publish_id': init['publish_id']},
                         token=token)['data'].get('status')
        if status in ('SEND_TO_USER_INBOX', 'PUBLISH_COMPLETE', 'FAILED'):
            break
        time.sleep(3)
    result = 'sent_to_inbox' if status in ('SEND_TO_USER_INBOX', 'PUBLISH_COMPLETE') else 'failed' if status == 'FAILED' else 'processing'
    tmp = state.with_suffix('.tmp')
    tmp.write_text(json.dumps({'status': result, 'publish_id': init['publish_id'], 'tiktok_status': status}), encoding='utf-8')
    os.replace(tmp, state)
    if result == 'failed':
        raise SystemExit(f'TikTok processing failed for {init["publish_id"]}')
    print('TikTok draft:', result, init['publish_id'])


def caption(data, limit=2200):
    """Caption to paste in the TikTok app; the draft API cannot set one."""
    text = f'{data["title"]}\n\n{data["description"]}'
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    auth = sub.add_parser('auth', help='Log in to TikTok for a profile (opens a browser)')
    auth.add_argument('--profile', required=True)
    up = sub.add_parser('upload', help='Send a validated video to the TikTok inbox as a draft')
    up.add_argument('--profile', required=True)
    up.add_argument('manifest', type=Path)
    args = parser.parse_args()
    profile = profiles.load(args.profile)
    if args.command == 'auth':
        authorize(profile)
    else:
        upload_draft(profile, args.manifest.resolve())


if __name__ == '__main__':
    main()
