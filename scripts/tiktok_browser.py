#!/usr/bin/env python3
"""TikTok through the website, one browser session per channel profile. Runs in the app container
(scripts/app_start.sh) on a virtual screen the owner watches through noVNC, or on a desktop host.

No TikTok API and no AI agent: Playwright drives a visible Chromium with a persistent session under
credentials/tiktok-browser/<profile>/. The owner logs in by hand; automation stops for CAPTCHA or verification.
Preparing a video selects the file and fills the caption, then stops before Post: the owner checks and posts.
With --post (profiles that turned on automatic posting) it also clicks Post and records the result. The worker
posts queued videos itself once their time comes, so a YouTube upload only has to queue the TikTok post.

    .venv/bin/python scripts/tiktok_browser.py serve                      local worker for the web UI
    .venv/bin/python scripts/tiktok_browser.py login --profile <name>      open a browser to log in
    .venv/bin/python scripts/tiktok_browser.py prepare --profile <name> [--post] <outputs/.../manifest.json>
    python3 scripts/tiktok_browser.py queue --profile <name> [--now] <outputs/.../manifest.json>

The worker listens on 127.0.0.1 only and needs the token in credentials/tiktok-worker.token, which the
web UI container reads from the shared workspace. It runs login and prepare as child processes.
"""
import argparse
import fcntl
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import profiles
import store
import tiktok
from validate_video import validate

ROOT = profiles.ROOT
OUTPUTS = ROOT / 'outputs'
STATE_FILE = 'tiktok-browser-state.json'
TOKEN_FILE = profiles.CREDENTIALS / 'tiktok-worker.token'
DEFAULT_URL = 'http://127.0.0.1:8767'
HINT = ('Worker TikTok belum berjalan. Di container app ia dimulai otomatis (cek docker compose logs app); '
        'di luar Docker jalankan: .venv/bin/python scripts/tiktok_browser.py serve')
LOGIN_URL = 'https://www.tiktok.com/login'
PROFILE_URL = 'https://www.tiktok.com/profile'  # redirects to /@<username> when logged in
UPLOAD_URL = 'https://www.tiktok.com/tiktokstudio/upload?from=webapp'
LOGIN_TIMEOUT = 600
READY_TIMEOUT = 600
REVIEW_TIMEOUT = 3600
SCREEN_SIZE = os.environ.get('TIKTOK_SCREEN_SIZE', '1440,900')
POST_TIMEOUT = 180
QUEUE_INTERVAL = 60
# file, caption, post and dialog were seen on TikTok Studio upload (2026-12-26); progress and captcha are
# still guesses. Update here when the site changes; tests/test_tiktok_browser.py mirrors them in a fixture page.
SELECTORS = {
    'file': 'input[type="file"][accept*="video"]',
    'caption': '[data-e2e="caption_container"] [contenteditable="true"]',
    'post': 'button[data-e2e="post_video_button"]',
    'progress': '[role="progressbar"]',
    'captcha': '#captcha-verify-container, #captcha_container, iframe[src*="captcha"]',
    # Account-setting prompts such as "Turn on automatic content checks?"; the owner answers them.
    'dialog': '.TUXModal-overlay, [role="dialog"]',
    # Feature tour ("New editing features added", Got it): a tutorial, not a setting, so it is closed.
    'tour': '.react-joyride__overlay',
    'visibility': '[data-e2e="video_visibility_container"] [role="combobox"]',
}
EVERYONE = re.compile(r'^\s*(Everyone|Semua orang)', re.I)
# "Continue to post?" while TikTok's copyright check still runs; after posting TikTok opens the content list.
POST_NOW = re.compile(r'^\s*(Post now|Posting sekarang)\s*$', re.I)
POSTED_URL = re.compile(r'/tiktokstudio/content')
SESSION_COOKIE = 'sessionid'  # only its presence is checked; values are never read or logged
# Statuses per video. Only these may be retried: nothing reached TikTok, or the run died before the file did.
# 'queued' waits for the worker to post it; until then the owner may still prepare it by hand.
RETRYABLE = {'queued', 'preparing', 'failed', 'needs_login', 'captcha'}
REFUSED = {
    'posting': 'Video ini sedang diposting otomatis ke TikTok',
    'published': 'Video ini sudah diposting otomatis ke TikTok',
    'uploading': 'Penyiapan TikTok video ini sedang berjalan atau terhenti di tengah upload',
    'ready': 'Video ini sedang menunggu pemeriksaan di browser TikTok',
    'closed': 'Browser TikTok untuk video ini sudah ditutup; periksa profil TikTok sebelum mencoba lagi',
    'uncertain': 'Status TikTok video ini tidak pasti; periksa profil TikTok sebelum mencoba lagi',
    'published_by_user': 'Video ini sudah ditandai terbit di TikTok',
}
RUNNING = {}
_running_lock = threading.Lock()


class Blocked(RuntimeError):
    """Automation stopped for a reason the owner can act on; status is the per-video status."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


# ---------- sessions ----------

def session_root():
    return profiles.CREDENTIALS / 'tiktok-browser'


def session_path(name):
    return session_root() / profiles.check_name(name)


def login_status_path(name):
    return session_root() / (profiles.check_name(name) + '.status.json')


@contextmanager
def session_lock(name):
    root = session_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root.chmod(0o700)
    lock = root / (profiles.check_name(name) + '.lock')
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, 'w') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Browser profil ini sedang digunakan') from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def locked_elsewhere(name):
    """True while another process (an earlier worker's child, a CLI run) holds the profile's browser."""
    try:
        with session_lock(name):
            return False
    except RuntimeError:
        return True


def has_session(name):
    path = session_path(name)
    return path.is_dir() and any(path.iterdir())


def linked_username(profile):
    """Account the owner confirmed for this profile; the old API open_id is not a browser session."""
    return (profile.get('tiktok') or {}).get('browser_username') or None


def auto_post(profile):
    """True when the owner asked for YouTube uploads to be posted to TikTok too."""
    return bool(linked_username(profile) and (profile.get('tiktok') or {}).get('auto_post'))


def write_json(path, data):
    tmp = path.with_name('.' + path.name + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    os.replace(tmp, path)


def write_login(name, status, message='', username=None):
    session_root().mkdir(mode=0o700, parents=True, exist_ok=True)
    write_json(login_status_path(name), {'status': status, 'message': message, 'username': username,
                                         'updated': int(time.time())})


def read_login(name):
    try:
        return json.loads(login_status_path(name).read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return None


@contextmanager
def browser(name):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise RuntimeError('Playwright belum terpasang; jalankan .venv/bin/pip install playwright '
                           'lalu .venv/bin/python -m playwright install chromium') from None
    directory = session_path(name)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    with sync_playwright() as playwright:
        # On the container's virtual screen there is no window manager to place or size the window.
        args = ['--window-position=0,0', f'--window-size={SCREEN_SIZE}'] if sys.platform == 'linux' else []
        context = playwright.chromium.launch_persistent_context(str(directory), headless=False, no_viewport=True, args=args)
        try:
            yield context
        finally:
            try:
                context.close()
            except Exception:
                pass  # the owner already closed the window


def wait_closed(context, timeout):
    """Wait until the owner closes every browser window, or the timeout passes."""
    deadline = time.time() + timeout
    while context.pages and time.time() < deadline:
        try:
            context.pages[0].wait_for_timeout(500)
        except Exception:
            if context.pages:
                raise


# ---------- pages ----------

def username_from_url(url):
    match = re.match(r'^/@([A-Za-z0-9._]+)/?$', urlparse(url).path)
    return match.group(1).lower() if match else None


def read_identity(page):
    """Username of the logged-in account from the profile redirect, or None when nobody is logged in."""
    page.goto(PROFILE_URL, wait_until='domcontentloaded', timeout=60000)
    try:
        page.wait_for_url(re.compile(r'/@[A-Za-z0-9._]+|/login'), timeout=30000)
    except Exception:
        return None
    return username_from_url(page.url)


def check_page(page):
    if '/login' in urlparse(page.url).path:
        raise Blocked('needs_login', 'Sesi TikTok tidak aktif; login ulang dari kartu TikTok')
    if page.locator(SELECTORS['captcha']).count():
        raise Blocked('captcha', 'TikTok meminta verifikasi (CAPTCHA). Selesaikan di browser, tutup browser, '
                                 'lalu siapkan ulang video ini')


def dismiss_tour(page):
    for _ in range(3):
        if not page.locator(SELECTORS['tour']).filter(visible=True).count():
            return
        page.keyboard.press('Escape')
        page.wait_for_timeout(500)


def set_visibility(page, timeout=10):
    """Choose Everyone under "Who can see this post"; False when the account (e.g. a private one) has no such option."""
    combo = page.locator(SELECTORS['visibility']).first
    try:
        combo.wait_for(state='visible', timeout=timeout * 1000)
    except Exception:
        return False
    dismiss_tour(page)
    if EVERYONE.match(combo.inner_text()):
        return True
    combo.click()
    option = page.locator('[role="option"]').filter(visible=True).filter(has_text=EVERYONE)
    try:
        option.first.wait_for(state='visible', timeout=3000)
    except Exception:
        page.keyboard.press('Escape')
        return False
    option.first.click()
    return bool(EVERYONE.match(combo.inner_text()))


def fill_upload(page, video, text, timeout=60, on_selected=None, on_dialog=None):
    """Select the video and replace the caption. Never clicks Post, and never answers TikTok's dialogs:
    while one covers the form, wait for the owner (up to ten times timeout)."""
    file_input = page.locator(SELECTORS['file']).first
    try:
        file_input.wait_for(state='attached', timeout=timeout * 1000)
    except Exception:
        raise Blocked('failed', 'Halaman upload TikTok berubah: kolom file video tidak ditemukan') from None
    if on_selected:
        on_selected()  # recorded first: TikTok may receive the file even if this call then fails
    file_input.set_input_files(str(video))
    editor = page.locator(SELECTORS['caption']).first
    try:
        editor.wait_for(state='visible', timeout=timeout * 1000)
    except Exception:
        raise Blocked('failed', 'Halaman upload TikTok berubah: kolom caption tidak ditemukan') from None
    dialog_deadline, click_deadline, noted = time.time() + timeout * 10, None, False
    while True:
        if page.locator(SELECTORS['dialog']).filter(visible=True).count():
            if not noted and on_dialog:
                on_dialog('TikTok menampilkan dialog; pilih sendiri di browser, lalu penyiapan berlanjut')
            noted, click_deadline = True, None  # the owner's time with a dialog does not count against the click
            if time.time() > dialog_deadline:
                raise Blocked('failed', 'Dialog TikTok belum dijawab; selesaikan di browser lalu siapkan ulang')
            page.wait_for_timeout(500)
            continue
        dismiss_tour(page)
        click_deadline = click_deadline or time.time() + timeout
        try:
            editor.click(timeout=3000)
            break
        except Exception:
            if time.time() > click_deadline:
                raise Blocked('failed', 'Kolom caption TikTok tidak bisa diklik; halaman mungkin berubah') from None
    page.keyboard.press('ControlOrMeta+A')
    page.keyboard.press('Delete')
    for i, line in enumerate(text.split('\n')):
        if i:
            page.keyboard.press('Enter')
        if line:
            page.keyboard.insert_text(line)


def wait_ready(page, timeout=READY_TIMEOUT):
    """Wait until the upload finished processing: Post is enabled and no progress bar is showing."""
    deadline = time.time() + timeout
    post = page.locator(SELECTORS['post']).first
    while time.time() < deadline:
        check_page(page)
        busy = page.locator(SELECTORS['progress']).filter(visible=True).count()
        if not busy and post.count() and post.is_enabled() and post.get_attribute('aria-disabled') != 'true':
            return
        page.wait_for_timeout(500)
    raise Blocked('failed', f'Upload TikTok belum siap setelah {timeout} detik; periksa browser')


def post_video(page, timeout=POST_TIMEOUT):
    """Click Post, confirm TikTok's "Continue to post?" prompt, and wait for the content list that follows."""
    page.locator(SELECTORS['post']).first.click()
    deadline = time.time() + timeout
    while time.time() < deadline:
        if POSTED_URL.search(page.url):
            return
        check_page(page)
        confirm = page.locator(SELECTORS['dialog']).filter(visible=True).get_by_role('button', name=POST_NOW)
        if confirm.count():
            confirm.first.click()
        page.wait_for_timeout(1000)
    raise Blocked('uncertain', 'Post sudah diklik tapi TikTok tidak membuka daftar konten; periksa profil TikTok')


# ---------- operations ----------

def login(name):
    profiles.load(name)  # Only existing channels may acquire a browser session.
    with session_lock(name):
        write_login(name, 'running', 'Selesaikan login di jendela browser yang terbuka')
        username = None
        try:
            with browser(name) as context:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(LOGIN_URL, wait_until='domcontentloaded', timeout=60000)
                print('Login manual di browser; aplikasi menutupnya sendiri setelah akun terbaca.', flush=True)
                deadline, checked = time.time() + LOGIN_TIMEOUT, 0
                while context.pages and time.time() < deadline and not username:
                    cookie = any(c['name'] == SESSION_COOKIE for c in context.cookies('https://www.tiktok.com'))
                    left = '/login' not in urlparse(context.pages[0].url).path
                    if (cookie or left) and time.time() - checked > 5:
                        checked = time.time()
                        probe = context.new_page()  # leave the owner's tab alone, e.g. during 2FA
                        try:
                            username = read_identity(probe)
                        finally:
                            probe.close()
                    try:
                        if context.pages:
                            context.pages[0].wait_for_timeout(1000)
                    except Exception:
                        if context.pages:
                            raise
        except Exception as error:
            write_login(name, 'failed', f'Login TikTok gagal: {str(error).splitlines()[0][:200]}')
            raise
        if not username:
            write_login(name, 'failed', 'Akun TikTok tidak terbaca: browser ditutup atau waktu habis sebelum login selesai')
            raise RuntimeError('Akun TikTok tidak terbaca')
        write_login(name, 'awaiting_confirm', 'Periksa akun ini lalu konfirmasi di kartu TikTok', username)
        print(f'Browser login sebagai @{username}; konfirmasi di UI.', flush=True)


def resolve_manifest(name, rel):
    """A manifest under outputs/ that belongs to profile name, given relative to the workspace."""
    rel = Path(str(rel))
    path = (ROOT / rel).resolve()
    if rel.is_absolute() or not path.is_relative_to(OUTPUTS.resolve()) or path.name != 'manifest.json' \
            or not path.is_file():
        raise ValueError('Manifest tidak valid')
    if any(part.startswith('archive-') for part in rel.parts):
        raise ValueError('Video arsip tidak bisa diunggah dari sini')
    if profiles.owner(path) != name:
        raise ValueError(f'Video ini bukan milik profile {name}')
    return path


def read_state(manifest):
    path = manifest.with_name(STATE_FILE)
    if not path.exists():
        return None
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return {'status': 'unreadable'}
    return state if isinstance(state, dict) else {'status': 'unreadable'}


def write_state(manifest, status, message='', **extra):
    write_json(manifest.with_name(STATE_FILE), {'status': status, 'message': message, 'updated': int(time.time()),
                                                **extra})


def claim(manifest):
    """Mark a video as being prepared; the caller holds the profile's session lock."""
    if manifest.with_name(tiktok.STATE_FILE).exists():
        raise ValueError('Video ini sudah dikirim sebagai draft lewat TikTok API lama; periksa inbox TikTok dulu')
    state = read_state(manifest)
    if state and state.get('status') not in RETRYABLE:
        raise ValueError(REFUSED.get(state.get('status'), 'Status TikTok video ini tidak terbaca; periksa dulu'))
    write_state(manifest, 'preparing')


def queue(name, manifest_rel, post_at):
    """Ask the worker to post this video at post_at (epoch seconds); refused once TikTok may have it."""
    manifest = resolve_manifest(name, manifest_rel)
    if manifest.with_name(tiktok.STATE_FILE).exists():
        raise ValueError('Video ini sudah dikirim sebagai draft lewat TikTok API lama; periksa inbox TikTok dulu')
    state = read_state(manifest)
    if state and state.get('status') not in RETRYABLE:
        raise ValueError(REFUSED.get(state.get('status'), 'Status TikTok video ini tidak terbaca; periksa dulu'))
    write_state(manifest, 'queued', 'Menunggu jadwal untuk diposting otomatis ke TikTok', post_at=int(post_at))


def due(now=None):
    """(profile, manifest relative to the workspace) for every queued video whose time has come."""
    now = time.time() if now is None else now
    for path in sorted(OUTPUTS.rglob(STATE_FILE)):
        if any(part.startswith('archive-') for part in path.relative_to(OUTPUTS).parts):
            continue
        state = read_state(path.with_name('manifest.json')) or {}
        if state.get('status') == 'queued' and isinstance(state.get('post_at'), int) and state['post_at'] <= now:
            name = profiles.owner(path)
            if name:
                yield name, str(path.with_name('manifest.json').relative_to(ROOT))


def prepare(name, manifest_rel, post=False):
    profile = profiles.load(name)
    expected = linked_username(profile)
    if not expected:
        raise ValueError('TikTok belum terhubung untuk profil ini; login dan konfirmasi akun dulu')
    manifest = resolve_manifest(name, manifest_rel)
    data = validate(manifest)
    video = (manifest.parent / data['video']).resolve()
    with session_lock(name):
        claim(manifest)
        selected, clicked = [], []

        def unsure():
            # Once the file is in, only an owner-held browser or a clicked Post can have published it.
            return bool(selected) and (not post or bool(clicked))

        def on_selected():
            selected.append(True)
            write_state(manifest, 'uploading', 'Video sedang diunggah di browser', username=expected)

        try:
            with browser(name) as context:
                page = context.pages[0] if context.pages else context.new_page()
                try:
                    user = read_identity(page)
                    if user is None:
                        raise Blocked('needs_login', 'Sesi TikTok tidak aktif; login ulang dari kartu TikTok')
                    if user != expected:
                        raise Blocked('failed', f'Browser login sebagai @{user}, bukan @{expected}; upload dihentikan')
                    page.goto(UPLOAD_URL, wait_until='domcontentloaded', timeout=60000)
                    check_page(page)
                    fill_upload(page, video, tiktok.caption(data), on_selected=on_selected,
                                on_dialog=lambda note: write_state(manifest, 'uploading', note, username=expected))
                    public = set_visibility(page)
                    wait_ready(page)
                    if post:
                        if not public:
                            raise Blocked('failed', 'Opsi Everyone tidak tersedia (akun TikTok private?); video tidak '
                                                    'diposting otomatis')
                        write_state(manifest, 'posting', 'Post diklik otomatis; menunggu TikTok', username=user)
                        clicked.append(True)
                        post_video(page)
                        write_state(manifest, 'published', 'Diposting otomatis ke TikTok', username=user)
                        print('Diposting otomatis ke TikTok.', flush=True)
                        return
                    note = '' if public else (' PERHATIAN: opsi Everyone tidak tersedia (akun TikTok private?); '
                                              'video ini tidak publik kecuali privasi akun diubah.')
                    write_state(manifest, 'ready', 'Periksa di browser lalu klik Post sendiri; tutup browser setelah '
                                                   'selesai.' + note, username=user)
                    print('Siap: periksa video di browser, klik Post sendiri, lalu tutup browser.', flush=True)
                    wait_closed(context, REVIEW_TIMEOUT)
                except Blocked as error:
                    # The browser closes at once: posting by hand here would leave a retryable state behind.
                    write_state(manifest, 'uncertain' if unsure() else error.status, error.message, username=expected)
                    print(error.message, flush=True)
                    raise RuntimeError(error.message) from None
        except RuntimeError as error:
            if read_state(manifest).get('status') in ('preparing', 'uploading', 'ready', 'posting'):
                write_state(manifest, 'uncertain' if unsure() else 'failed', str(error), username=expected)
            raise
        except Exception as error:
            write_state(manifest, 'uncertain' if unsure() else 'failed',
                        f'Browser TikTok gagal: {str(error).splitlines()[0][:200] if str(error) else type(error).__name__}')
            raise RuntimeError('Browser TikTok gagal') from error
        write_state(manifest, 'closed', 'Browser ditutup. Hasilnya tidak bisa dipastikan dari sini; periksa profil '
                                        'TikTok, lalu tandai terbit atau hapus status', username=expected)


# ---------- worker ----------

def ensure_token():
    try:
        token = TOKEN_FILE.read_text(encoding='utf-8').strip()
        if token:
            return token
    except OSError:
        pass
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    tmp = TOKEN_FILE.with_name('.' + TOKEN_FILE.name + '.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as handle:
        handle.write(token)
    os.replace(tmp, TOKEN_FILE)
    return token


def spawn(name, op, *extra):
    if op == 'login':
        log = OUTPUTS / 'ui-auth' / f'{name}-tiktok-browser.log'
    else:
        log = (ROOT / extra[0]).with_name('ui-tiktok-browser.log')
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open('a', encoding='utf-8') as out:
        out.write(f'\n$ tiktok_browser {op} {name} {" ".join(extra)} ({time.strftime("%Y-%m-%d %H:%M:%S")})\n')
        out.flush()
        return subprocess.Popen([sys.executable, '-u', str(Path(__file__).resolve()), op, '--profile', name, *extra],
                                cwd=ROOT, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                start_new_session=True)


def running(name):
    with _running_lock:
        job = RUNNING.get(name)
        if job and job['proc'].poll() is not None:
            del RUNNING[name]
            job = None
        return job


def start(name, op, *extra):
    with _running_lock:
        job = RUNNING.get(name)
        if job and job['proc'].poll() is None or locked_elsewhere(name):
            raise RuntimeError('Browser TikTok profil ini masih dipakai; selesaikan atau tutup browsernya dulu')
        RUNNING[name] = {'op': op, 'manifest': extra[0] if extra else None, 'proc': spawn(name, op, *extra)}


def run_due():
    """Start the post for each queued video that is due; a busy profile waits for the next round."""
    for name, rel in due():
        try:
            start(name, 'prepare', rel, '--post')
        except RuntimeError:
            continue
        except ValueError as error:
            manifest = ROOT / rel
            write_state(manifest, 'failed', f'Post otomatis TikTok dibatalkan: {error}')


def post_queue():
    while True:
        try:
            run_due()
        except Exception as error:  # the next round tries again
            print(f'Antrean TikTok: {error}', file=sys.stderr, flush=True)
        time.sleep(QUEUE_INTERVAL)


def disconnect(name):
    if running(name):
        raise RuntimeError('Browser TikTok profil ini masih dipakai; tutup dulu')
    with session_lock(name):
        if session_path(name).exists():
            shutil.rmtree(session_path(name))
        login_status_path(name).unlink(missing_ok=True)


def status():
    result = {}
    for name in profiles.names():
        job = running(name)
        op = job['op'] if job else 'browser' if locked_elsewhere(name) else None
        result[name] = {'session': has_session(name), 'running': op,
                        'manifest': job['manifest'] if job else None, 'login': read_login(name)}
    return result


class Worker(BaseHTTPRequestHandler):
    server_version = 'TikTokBrowserWorker'
    HOSTS = ('127.0.0.1', 'localhost', 'host.docker.internal')

    def log_message(self, fmt, *args):
        if self.path != '/status':
            sys.stderr.write('%s %s\n' % (self.log_date_time_string(), fmt % args))

    def reply(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        if (self.headers.get('Host') or '').rsplit(':', 1)[0] not in self.HOSTS:
            self.reply(403, {'ok': False, 'error': 'Host ditolak'})
            return False
        given = (self.headers.get('Authorization') or '').removeprefix('Bearer ')
        if not hmac.compare_digest(given.encode(), ensure_token().encode()):
            self.reply(401, {'ok': False, 'error': 'Token worker TikTok tidak cocok'})
            return False
        return True

    def do_GET(self):
        if not self.allowed():
            return
        if self.path == '/status':
            return self.reply(200, {'ok': True, 'profiles': status()})
        self.reply(404, {'ok': False, 'error': 'Tidak ditemukan'})

    def do_POST(self):
        if not self.allowed():
            return
        if self.path not in ('/login', '/prepare', '/disconnect'):
            return self.reply(404, {'ok': False, 'error': 'Operasi tidak dikenal'})
        try:
            length = int(self.headers.get('Content-Length') or 0)
            if length > 4096:
                raise ValueError('Permintaan terlalu besar')
            data = json.loads(self.rfile.read(length) or b'{}')
            name = str(data.get('profile', ''))
            profiles.load(name)
            if self.path == '/login':
                start(name, 'login')
            elif self.path == '/prepare':
                rel = str(data.get('manifest', ''))
                resolve_manifest(name, rel)
                start(name, 'prepare', rel, *(['--post'] if data.get('post') is True else []))
            else:
                disconnect(name)
            self.reply(200, {'ok': True})
        except RuntimeError as error:
            self.reply(409, {'ok': False, 'error': str(error)})
        except (ValueError, TypeError, AttributeError, json.JSONDecodeError, store.sqlite3.Error) as error:
            self.reply(400, {'ok': False, 'error': str(error)})


def serve(port):
    ensure_token()
    threading.Thread(target=post_queue, daemon=True).start()
    server = ThreadingHTTPServer(('127.0.0.1', port), Worker)
    print(f'Worker TikTok di http://127.0.0.1:{port}; token di {TOKEN_FILE.relative_to(ROOT)}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


# ---------- client (web UI) ----------

def worker_url():
    return store.setting('TIKTOK_WORKER_URL', DEFAULT_URL).rstrip('/')


def call(path, body=None, timeout=5):
    """One request to the worker; every failure is a ValueError with a message for the UI."""
    try:
        token = TOKEN_FILE.read_text(encoding='utf-8').strip()
    except OSError:
        raise ValueError(HINT) from None
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(worker_url() + path, data=data, method='POST' if data is not None else 'GET',
                                 headers={'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        try:
            message = json.loads(error.read()).get('error')
        except (ValueError, AttributeError):
            message = None
        raise ValueError(message or f'Worker TikTok HTTP {error.code}') from None
    except (urllib.error.URLError, OSError, ValueError):
        raise ValueError(HINT) from None


def queue_upload(name, manifest_rel, now=False):
    """After a YouTube upload: queue the TikTok post at the YouTube time when the profile asked for it."""
    if not auto_post(profiles.load(name)):
        return 'TikTok: post otomatis tidak aktif untuk profil ini'
    when = time.time()
    if not now:
        manifest = resolve_manifest(name, manifest_rel)
        publish = json.loads(manifest.read_text(encoding='utf-8')).get('publish_at') or ''
        try:
            when = max(when, datetime.fromisoformat(publish.replace('Z', '+00:00')).timestamp())
        except ValueError:
            pass  # no usable time: post now, like the YouTube upload
    queue(name, manifest_rel, when)
    return f'TikTok: diantrekan untuk diposting otomatis {datetime.fromtimestamp(when):%Y-%m-%d %H:%M}'


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    srv = sub.add_parser('serve', help='Run the local worker for the web UI')
    srv.add_argument('--port', type=int, default=urlparse(DEFAULT_URL).port)
    log = sub.add_parser('login', help='Open a browser to log in to TikTok for a profile')
    log.add_argument('--profile', required=True)
    prep = sub.add_parser('prepare', help='Select the video and fill the caption on TikTok, then stop before Post')
    prep.add_argument('--profile', required=True)
    prep.add_argument('--post', action='store_true', help='Also click Post (profiles with automatic posting)')
    prep.add_argument('manifest')
    que = sub.add_parser('queue', help='Queue an automatic TikTok post after a YouTube upload, if the profile wants it')
    que.add_argument('--profile', required=True)
    que.add_argument('--now', action='store_true', help='Post now instead of at the manifest publish_at')
    que.add_argument('manifest')
    args = parser.parse_args()
    try:
        if args.command == 'serve':
            serve(args.port)
        elif args.command == 'login':
            login(args.profile)
        elif args.command == 'queue':
            print(queue_upload(args.profile, args.manifest, args.now))
        else:
            prepare(args.profile, args.manifest, post=args.post)
    except (ValueError, RuntimeError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
