#!/usr/bin/env python3
"""Instagram Reels for one channel profile: Facebook Login for Business and publishing a validated video as a Reel.

The Instagram Professional account must be linked to a Facebook Page. App credentials come from INSTAGRAM_APP_ID and
INSTAGRAM_APP_SECRET (app settings, else .env). Register the redirect URI
http://localhost:<INSTAGRAM_REDIRECT_PORT, default 3456>/callback/ in the Meta app (Facebook Login for Business).
The long-lived user token lasts about 60 days and cannot be refreshed; log in again before it expires.

    python3 scripts/instagram.py auth --profile P
    python3 scripts/instagram.py publish --profile P [--dry-run] [--caption-file F] <manifest>
    python3 scripts/instagram.py publish --profile P --check <manifest>   resolve a lost publish response
"""
import argparse
import fcntl
import json
import os
import re
import secrets
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import profiles
import store
from validate_video import validate

API = 'https://graph.facebook.com/v24.0'
DIALOG = 'https://www.facebook.com/v24.0/dialog/oauth'
UPLOAD = 'https://rupload.facebook.com/ig-api-upload/v24.0/'
SCOPES = 'instagram_basic,instagram_content_publish,pages_show_list,pages_read_engagement,business_management'
STATE_FILE = 'instagram-upload-state.json'
TEST_STATE_FILE = 'instagram-test-state.json'
LOCK_FILE = 'instagram.lock'
MAX_SIZE = 300 * 1024 * 1024
CAPTION_LIMIT = 2200
DEFAULT_TTL = 60 * 86400  # Meta's long-lived user token, when the response leaves out expires_in
EXPIRES_SOON = 7 * 86400
POLL_INTERVAL = 5
POLL_LIMIT = 600
UNCERTAIN = 'Status publikasi tidak pasti; periksa akun Instagram sebelum mencoba lagi'
SECRET_PARAMS = ('access_token', 'client_secret', 'fb_exchange_token', 'code')
GENERIC_CODES = (1, 2, 4, 17, 32)  # unknown, temporarily unavailable, rate limits: the call may have run


class MetaError(RuntimeError):
    """A Meta API or network failure; the message is already free of tokens.

    definite: Meta answered with a clear rejection, so the call did not take effect.
    """

    def __init__(self, message, definite=False):
        super().__init__(message)
        self.definite = definite


def env(key, default=''):
    return store.setting(key, default)


def configured():
    return bool(env('INSTAGRAM_APP_ID') and env('INSTAGRAM_APP_SECRET'))


def app():
    if not configured():
        raise SystemExit('INSTAGRAM_APP_ID and INSTAGRAM_APP_SECRET are required (app settings or .env)')
    return env('INSTAGRAM_APP_ID'), env('INSTAGRAM_APP_SECRET')


def redirect_uri():
    port = env('INSTAGRAM_REDIRECT_PORT', '3456')
    if not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(f'INSTAGRAM_REDIRECT_PORT harus nomor port 1-65535, bukan {port!r}')
    return f'http://localhost:{int(port)}/callback/'


def token_path(profile):
    return profiles.CREDENTIALS / f'instagram-token-{profile["name"]}.json'


def redact(text, *hidden):
    text = re.sub(r'(access_token=)[^&\s"\'<>]+', r'\1***', str(text))
    for value in hidden:
        if value:
            text = text.replace(value, '***')
    return text


def send(req, hidden, timeout=60):
    """Open req and return its JSON; Meta's error message is passed through without secrets.

    MetaError.definite is True only when Meta clearly rejected the call: an HTTP 4xx with a JSON error that is not
    transient and not one of the generic codes (1, 2, 4, 17, 32). No response, a timeout, a 5xx or a transient error
    may hide a call that succeeded.
    """
    status = 200
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            result = json.loads(response.read() or b'{}')
    except urllib.error.HTTPError as error:
        status = error.code
        try:
            result = json.loads(error.read() or b'{}')
        except json.JSONDecodeError:
            raise MetaError(f'Meta HTTP {status}') from None
        finally:
            error.close()
        debug = result.get('debug_info') if isinstance(result, dict) else None
        if isinstance(debug, dict) and debug.get('message') and not isinstance(result.get('error'), dict):
            raise MetaError(redact(f'Meta HTTP {status}: {debug["message"]}', *hidden)) from None
        if not isinstance(result, dict) or not isinstance(result.get('error'), dict):
            raise MetaError(f'Meta HTTP {status}') from None
    except (urllib.error.URLError, OSError) as error:
        raise MetaError(redact(f'Koneksi ke Meta gagal: {error}', *hidden)) from None
    err = result.get('error')
    if isinstance(err, dict):
        code = err.get('code')
        label = f'{code}/{err["error_subcode"]}' if err.get('error_subcode') else code
        message = f'Meta error {label}: {err.get("message")}'
        if err.get('fbtrace_id'):
            message += f' (fbtrace_id {err["fbtrace_id"]})'
        definite = 400 <= status < 500 and not err.get('is_transient') and code not in GENERIC_CODES
        raise MetaError(redact(message, *hidden), definite=definite)
    return result


def need_id(result):
    if not result.get('id'):
        raise MetaError('Respons Meta tanpa id')
    return result['id']


def request(method, path, params=None, token=None):
    """Graph API call; path is relative to API. The token goes in the parameters, never in logs."""
    params = dict(params or {})
    if token:
        params['access_token'] = token
    body = urllib.parse.urlencode(params).encode()
    url = f'{API}/{path}'
    if method == 'GET':
        url += '?' + body.decode()
        body = None
    hidden = [str(params[k]) for k in SECRET_PARAMS if params.get(k)]
    return send(urllib.request.Request(url, data=body, method=method), hidden)


def upload_video(container_id, token, video):
    size = video.stat().st_size
    with video.open('rb') as source:
        req = urllib.request.Request(UPLOAD + container_id, data=source, method='POST', headers={
            'Authorization': 'OAuth ' + token, 'offset': '0', 'file_size': str(size), 'Content-Length': str(size)})
        result = send(req, [token], timeout=600)
    if not result.get('success'):
        raise MetaError('Upload video ke Instagram tidak dikonfirmasi')


@contextmanager
def locked(path):
    lock = path.with_suffix('.lock')
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open('w') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def write_private(path, data):
    tmp = path.with_suffix('.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(data, f)
    os.replace(tmp, path)


def save_token(path, token):
    record = {'access_token': token['access_token'], 'token_type': token.get('token_type', 'bearer'),
              'expires_at': time.time() + int(token.get('expires_in') or DEFAULT_TTL)}
    path.parent.mkdir(parents=True, exist_ok=True)
    with locked(path):
        write_private(path, record)


def load_token(profile):
    try:
        return json.loads(token_path(profile).read_text(encoding='utf-8'))
    except (OSError, ValueError):  # ValueError covers bad JSON and non-UTF-8 bytes
        return None


def token_info(profile):
    """Expiry of the saved token, without the token itself; None when not logged in."""
    token = load_token(profile)
    try:
        expires_at = float(token['expires_at'])
        if not token.get('access_token'):
            return None
    except (KeyError, TypeError, ValueError, AttributeError):
        return None  # a malformed token file counts as not logged in
    left = expires_at - time.time()
    return {'expires_at': expires_at, 'expires_soon': left < EXPIRES_SOON, 'expired': left <= 0}


def access_token(profile):
    info = token_info(profile)
    if not info:
        raise SystemExit(f'Instagram belum login untuk profil {profile["name"]}; login dulu')
    if info['expired']:
        raise SystemExit(f'Login Instagram untuk profil {profile["name"]} sudah kedaluwarsa; login ulang')
    return load_token(profile)['access_token']


def receive_code(url, uri, state):
    """Serve the local callback until Meta redirects back with a code for this state."""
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
            self.wfile.write(b'Login Instagram selesai; tab ini boleh ditutup.' if received.get('code')
                             else b'Login Instagram gagal atau dibatalkan.')

    server = HTTPServer((env('OAUTH_BIND_ADDR', '127.0.0.1'), urllib.parse.urlparse(uri).port), Callback)
    server.timeout = 5
    print('Please visit this URL to authorize Instagram:', url, flush=True)
    if not env('OAUTH_NO_BROWSER'):
        webbrowser.open(url)
    deadline = time.time() + 300
    while not received and time.time() < deadline:
        server.handle_request()
    server.server_close()
    if not received.get('code'):
        reason = received.get('error_description') or received.get('error_reason') or received.get('error') or 'timeout'
        raise SystemExit(f'Login Instagram tidak selesai: {reason}')
    return received['code']


def discover(token):
    """Instagram Professional accounts reachable through the user's Facebook Pages."""
    pages = request('GET', 'me/accounts', {'fields': 'name,instagram_business_account{id,username}', 'limit': 100},
                    token).get('data', [])
    found = []
    for item in pages:
        ig = item.get('instagram_business_account') or {}
        if ig.get('id'):
            found.append({'account_id': ig['id'], 'username': ig.get('username', ''), 'page': item.get('name', '')})
    return found


def authorize(profile):
    app_id, secret = app()
    state = secrets.token_urlsafe(24)
    uri = redirect_uri()
    query = {'client_id': app_id, 'redirect_uri': uri, 'state': state, 'response_type': 'code'}
    # Facebook Login for Business: a login configuration holds the permissions instead of scope.
    config_id = env('INSTAGRAM_CONFIG_ID')
    query.update({'config_id': config_id} if config_id else {'scope': SCOPES})
    url = DIALOG + '?' + urllib.parse.urlencode(query)
    code = receive_code(url, uri, state)
    exchanged = request('GET', 'oauth/access_token', {'client_id': app_id, 'client_secret': secret,
                                                      'redirect_uri': uri, 'code': code})
    short = exchanged['access_token']
    if exchanged.get('scope'):
        granted = {s.strip() for s in str(exchanged['scope']).split(',')}
    else:
        granted = {p.get('permission') for p in request('GET', 'me/permissions', token=short).get('data', [])
                   if p.get('status') == 'granted'}
    if 'instagram_content_publish' not in granted:
        raise SystemExit('Izin instagram_content_publish tidak diberikan; token tidak disimpan.')
    found = discover(short)
    if not found:
        raise SystemExit('Tidak ada akun Instagram Professional yang terhubung ke Page Facebook; token tidak disimpan.')
    expected = (profiles.raw(profile['name']).get('instagram') or {}).get('account_id')
    if expected and expected not in [a['account_id'] for a in found]:
        raise SystemExit('Akun Instagram yang terhubung ke profil ini tidak ada di login tersebut; token tidak disimpan.')
    long_lived = request('GET', 'oauth/access_token', {'grant_type': 'fb_exchange_token', 'client_id': app_id,
                                                       'client_secret': secret, 'fb_exchange_token': short})
    save_token(token_path(profile), long_lived)
    print(f'Token saved locally in credentials/{token_path(profile).name}')
    chosen = [a for a in found if a['account_id'] == expected] or (found if len(found) == 1 else [])
    if chosen:
        account = chosen[0]
        profiles.update(profile['name'], instagram={'account_id': account['account_id'],
                                                    'username': account['username'], 'candidates': []})
        print(f'Akun Instagram terhubung: @{account["username"]} ({account["account_id"]})')
    else:
        profiles.update(profile['name'], instagram={'account_id': '', 'username': '', 'candidates': found})
        print(f'{len(found)} akun Instagram ditemukan. Pilih akun Instagram di aplikasi.')


def select_account(profile_name, account_id):
    linked = profiles.raw(profile_name).get('instagram') or {}
    account = next((a for a in linked.get('candidates') or [] if a.get('account_id') == account_id), None)
    if not account:
        raise ValueError('Akun Instagram tidak ada di daftar pilihan; login ulang')
    profiles.update(profile_name, instagram={'account_id': account['account_id'], 'username': account['username'],
                                             'candidates': []})


def disconnect(profile_name):
    path = token_path(profiles.load(profile_name))
    with locked(path):
        path.unlink(missing_ok=True)
    profiles.update(profile_name, instagram=None)


def caption(data, limit=CAPTION_LIMIT):
    text = f'{data["title"]}\n\n{data["description"]}'
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def read_state(path):
    if not path.exists():
        return None
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        state = None
    if not isinstance(state, dict):
        raise SystemExit(f'File status Instagram rusak; periksa {path.name}')
    return state


def write_state(path, record):
    record['updated_at'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
    os.replace(tmp, path)


@contextmanager
def video_lock(manifest):
    with manifest.with_name(LOCK_FILE).open('w') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('Publikasi Instagram untuk video ini sedang berjalan') from None
        yield


def wait_until_finished(container_id, token):
    for _ in range(POLL_LIMIT // POLL_INTERVAL):
        info = request('GET', container_id, {'fields': 'status_code,status'}, token)
        status = info.get('status_code')
        if status == 'FINISHED':
            return
        if status in ('ERROR', 'EXPIRED'):
            raise MetaError(f'Pemrosesan Instagram {status}: {info.get("status") or "tanpa keterangan"}')
        time.sleep(POLL_INTERVAL)
    raise MetaError('Pemrosesan Instagram belum selesai setelah 10 menit')


def recover(profile, path, record):
    """The publish response was lost: only the container status decides; media_publish is never repeated."""
    token = access_token(profile)
    try:
        status = request('GET', record['container_id'], {'fields': 'status_code'}, token).get('status_code')
    except MetaError as error:
        raise SystemExit(f'{UNCERTAIN} ({error})') from None
    if status != 'PUBLISHED':
        raise SystemExit(f'{UNCERTAIN} (status container: {status})')
    record.update(status='published', error=None)
    write_state(path, record)
    print('Reel sudah terbit (dipulihkan dari status container)', record['container_id'])
    return record


def check(profile, manifest):
    """Resolve a lost publish response from the container status only; refuses every other state."""
    manifest = Path(manifest).resolve()
    if profiles.owner(manifest) != profile['name']:
        raise SystemExit(f'Manifest tidak berada di folder output profil {profile["name"]}')
    path = manifest.with_name(STATE_FILE)
    with video_lock(manifest):
        current = read_state(path)
        if not (current and current.get('status') == 'publishing' and not current.get('media_id')
                and current.get('container_id')):
            status = current.get('status') if current else 'tidak ada'
            raise SystemExit(f'Tidak ada publikasi tidak pasti untuk diperiksa (status: {status})')
        return recover(profile, path, current)


def publish(profile, manifest, caption_text=None, dry_run=False):
    """Publish one validated video as a Reel; a dry run stops after Meta finishes processing it."""
    manifest = Path(manifest).resolve()
    linked = profiles.raw(profile['name']).get('instagram') or {}
    if not linked.get('account_id'):
        raise SystemExit(f'Profil {profile["name"]} belum terhubung ke akun Instagram; login dulu')
    if profiles.owner(manifest) != profile['name']:
        raise SystemExit(f'Manifest tidak berada di folder output profil {profile["name"]}')
    try:
        data = validate(manifest)
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError, json.JSONDecodeError) as error:
        raise SystemExit(f'Validasi gagal: {error}') from None
    video = (manifest.parent / data['video']).resolve()
    if video.stat().st_size > MAX_SIZE:
        raise SystemExit('Video lebih dari 300 MB; Instagram menolaknya')
    text = caption(data) if caption_text is None else caption_text
    if len(text) > CAPTION_LIMIT:
        raise SystemExit(f'Caption lebih dari {CAPTION_LIMIT} karakter')
    path = manifest.with_name(TEST_STATE_FILE if dry_run else STATE_FILE)
    with video_lock(manifest):
        # A dry run never publishes, so it may always replace its own test state.
        current = None if dry_run else read_state(path)
        if current and current.get('status') == 'publishing' and not current.get('media_id'):
            return recover(profile, path, current)
        if current and current.get('status') != 'failed':
            raise SystemExit(f'Status Instagram video ini sudah ada ({current.get("status")}); '
                             'periksa sebelum mencoba lagi.')
        token = access_token(profile)
        record = {'status': 'started', 'account_id': linked['account_id'], 'username': linked.get('username', ''),
                  'container_id': None, 'media_id': None, 'permalink': None, 'error': None}

        def step(**changes):
            record.update(changes)
            write_state(path, record)

        step()
        try:
            container_id = need_id(request('POST', f'{linked["account_id"]}/media', {
                'media_type': 'REELS', 'upload_type': 'resumable', 'caption': text}, token))
            step(status='uploading', container_id=container_id)
            upload_video(container_id, token, video)
            step(status='processing')
            wait_until_finished(container_id, token)
        except Exception as error:
            message = redact(str(error) or type(error).__name__, token)
            step(status='failed', error=message)
            raise SystemExit(f'Publikasi Instagram gagal: {message}') from None
        if dry_run:
            step(status='ready')
            print('Uji selesai: video diproses Instagram tanpa dipublikasikan', container_id)
            return record
        step(status='publishing')
        try:
            media_id = need_id(request('POST', f'{linked["account_id"]}/media_publish',
                                       {'creation_id': container_id}, token))
        except Exception as error:
            message = redact(str(error) or type(error).__name__, token)
            if isinstance(error, MetaError) and error.definite:
                step(status='failed', error=message)  # Meta refused it, so nothing was published; retry is safe
                raise SystemExit(f'Publikasi Instagram ditolak: {message}') from None
            step(error=message)  # the Reel may be live; recovery decides on the next run
            raise SystemExit(f'{UNCERTAIN} ({message})') from None
        step(status='published', media_id=media_id)
        try:
            step(permalink=request('GET', media_id, {'fields': 'permalink'}, token).get('permalink'))
        except Exception as error:
            print('Permalink belum bisa diambil:', redact(str(error) or type(error).__name__, token))
        print('Reel dipublikasikan:', media_id, record['permalink'] or '')
        return record


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    auth = sub.add_parser('auth', help='Log in with Facebook for a profile (opens a browser)')
    auth.add_argument('--profile', required=True)
    pub = sub.add_parser('publish', help='Publish a validated video as an Instagram Reel')
    pub.add_argument('--profile', required=True)
    pub.add_argument('--dry-run', action='store_true', help='Upload and process, but stop before media_publish')
    pub.add_argument('--caption-file', type=Path, help='UTF-8 file with the caption (default: title and description)')
    pub.add_argument('--check', action='store_true',
                     help='Only resolve a lost publish response from the container status; never publishes')
    pub.add_argument('manifest', type=Path)
    args = parser.parse_args()
    profile = profiles.load(args.profile)
    try:
        if args.command == 'auth':
            authorize(profile)
        elif args.check:
            if args.dry_run or args.caption_file:
                raise SystemExit('--check tidak bisa digabung dengan --dry-run atau --caption-file')
            check(profile, args.manifest.resolve())
        else:
            text = args.caption_file.read_text(encoding='utf-8') if args.caption_file else None
            publish(profile, args.manifest.resolve(), text, args.dry_run)
    except (MetaError, ValueError) as error:
        raise SystemExit(str(error)) from None


if __name__ == '__main__':
    main()
