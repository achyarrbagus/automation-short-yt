#!/usr/bin/env python3
"""Studio app: per channel profile, generate videos, watch progress, review, upload and run the daily scheduler.

Runs as one container (`docker compose up -d app`) next to the production engine and calls its scripts
directly; the scheduler is a thread in this process. Published on 127.0.0.1 only; meant for a single local user.
"""
import argparse
import datetime as dt
import fcntl
import json
import mimetypes
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
OUTPUTS = ROOT / 'outputs'
JOBS = OUTPUTS / 'ui-jobs.json'
ZONE = ZoneInfo('Asia/Jakarta')
AGENTS = ('claude', 'codex', 'opencode', 'devin')
EXIT_MARK = 'UI_EXIT'
REQUEST_FILE = 'request.txt'  # user's idea or script for one batch
REQUEST_MAX = 8000
# Claude takes aliases or full model IDs; other agents list their available models.
CLAUDE_MODELS = ['fable', 'opus', 'sonnet', 'haiku', 'claude-fable-5-1', 'claude-opus-5-5', 'claude-sonnet-5-5',
                 'claude-haiku-4-5-20251001']
MODELS_TTL = 600
sys.path.insert(0, str(ROOT / 'scripts'))
from validate_video import validate  # noqa: E402
import profiles  # noqa: E402
import store  # noqa: E402
import accounts  # noqa: E402
import order  # noqa: E402
import instagram  # noqa: E402
import tiktok  # noqa: E402
import tiktok_browser  # noqa: E402
import scheduler as daily  # noqa: E402

_lock = threading.Lock()
_cache = {}
# Jobs of an earlier app run died with its container; their pids may be reused by now.
RUN_ID = uuid.uuid4().hex
SCHEDULER = OUTPUTS / 'scheduler.json'
SCHEDULER_HERE = False
_scheduler_lock = None


def now():
    return dt.datetime.now(ZONE)


def rel(path):
    return Path(path).resolve().relative_to(ROOT).as_posix()


def inside_outputs(relpath):
    path = (ROOT / relpath).resolve()
    if not path.is_relative_to(OUTPUTS.resolve()):
        raise ValueError('Path outside outputs')
    return path


# ---------- jobs ----------

def load_jobs():
    try:
        return json.loads(JOBS.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return []


def save_jobs(jobs):
    JOBS.parent.mkdir(parents=True, exist_ok=True)
    tmp = JOBS.with_suffix('.tmp')
    tmp.write_text(json.dumps(jobs, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp, JOBS)


def start_job(kind, command, log, then=None, **info):
    """Run command detached; the shell appends the exit code so status survives UI restarts.
    then runs only after command succeeded, and its own failure does not change the job's result."""
    log.parent.mkdir(parents=True, exist_ok=True)
    follow = f' && {{ {shlex.join(then)} || true; }}' if then else ''
    shell = f'{shlex.join(command)}{follow}; echo "{EXIT_MARK} $?"'
    with log.open('a', encoding='utf-8') as f:
        offset = f.tell()  # logs such as login logs are reused; this job's output starts here
        f.write(f'$ {shlex.join(command)}\n')
        f.flush()
        proc = subprocess.Popen(['sh', '-c', shell], cwd=ROOT, stdout=f, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, start_new_session=True, env=store.environ())
    job = {'id': f'{kind}-{int(time.time() * 1000)}', 'kind': kind, 'pid': proc.pid, 'run': RUN_ID,
           'log': rel(log), 'offset': offset, 'started': now().isoformat(timespec='seconds'), **info}
    with _lock:
        jobs = load_jobs()
        jobs.append(job)
        save_jobs(jobs)
    return job


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        # Reap our own finished children so they do not linger as zombies.
        done, _ = os.waitpid(pid, os.WNOHANG)
        return done == 0
    except ChildProcessError:
        return True


def tail(path, lines=12):
    try:
        text = path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return ''
    return '\n'.join(line for line in text.splitlines()[-lines:] if 'Container ' not in line)


def job_output(job):
    log = ROOT / job['log']
    if not log.exists():
        return ''
    with log.open('rb') as f:
        f.seek(job.get('offset', 0))
        return f.read().decode('utf-8', errors='replace')


def job_status(job):
    text = job_output(job)
    match = re.search(rf'^{EXIT_MARK} (\d+)$', text, re.M)
    if match:
        code = int(match.group(1))
        return ('done' if code == 0 else 'failed'), code
    if job.get('run') == RUN_ID and pid_alive(job['pid']):
        return 'running', None
    return 'stopped', None


def running_job(predicate):
    for job in load_jobs():
        if predicate(job) and job_status(job)[0] == 'running':
            return job
    return None


# ---------- progress and results ----------

STAGES = [
    ('naskah', ('script.txt', 'script.md', 'lines.json')),
    ('narasi', ('voice.mp3', 'out/narration.wav', 'narration.mp3')),
    ('treatment', ('TREATMENT.md',)),
    ('scene', ('index.html', 'make.py', 'scene.js')),
    ('render', ('out/video.mp4', 'out/video.mp4.lock', 'video.mp4')),
    ('manifest', ('manifest.json',)),
    ('final', ('video-with-backsound.mp4',)),
]


def story_stage(story):
    reached = [name for name, files in STAGES if any((story / f).exists() for f in files)]
    if not reached and any(story.glob('*.mp4')):
        reached = ['render']
    return reached


def probe_duration(video):
    key = ('dur', str(video), video.stat().st_mtime)
    if key not in _cache:
        try:
            out = subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                                           '-of', 'default=noprint_wrappers=1:nokey=1', str(video)], text=True, timeout=30)
            _cache[key] = round(float(out), 1)
        except (subprocess.SubprocessError, ValueError, OSError):
            _cache[key] = None
    return _cache[key]


def validation(manifest):
    key = ('val', str(manifest), manifest.stat().st_mtime)
    if key not in _cache:
        try:
            validate(manifest)
            _cache[key] = 'ok'
        except Exception as error:  # report any validator failure to the page
            _cache[key] = str(error)
    return _cache[key]


def read_json(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return None


def story_info(story):
    manifest = story / 'manifest.json'
    data = read_json(manifest) if manifest.exists() else None
    info = {'path': rel(story), 'stages': story_stage(story), 'title': None}
    if not data:
        return info
    video = story / str(data.get('video', ''))
    has_video = video.is_file() and video.suffix.lower() == '.mp4'
    poster = next((p for p in (story / 'poster.jpg', story / 'review.jpg') if p.exists()), None)
    uploads = {}
    for name in ('upload-state.json', 'private-test-state.json', tiktok.STATE_FILE, tiktok_browser.STATE_FILE,
                 instagram.STATE_FILE, instagram.TEST_STATE_FILE):
        state = read_json(story / name) if (story / name).exists() else None
        if isinstance(state, dict):
            uploads[name] = state
        elif name in (instagram.STATE_FILE, tiktok_browser.STATE_FILE) and (story / name).exists():
            uploads[name] = {'status': 'unreadable'}  # never offer a new publish over a state nobody can read
    info.update({
        'title': data.get('title'),
        'manifest': rel(manifest),
        'publish_at': data.get('publish_at'),
        'sources': [s for s in data.get('sources', []) if isinstance(s, str)],
        'video': rel(video) if has_video else None,
        'poster': rel(poster) if poster else None,
        'duration': probe_duration(video) if has_video else None,
        'valid': validation(manifest) if has_video else 'video tidak ada di folder ini',
        'uploads': uploads,
        'caption': tiktok.caption(data) if data.get('title') and data.get('description') else '',
        'ig_caption': instagram.caption(data) if data.get('title') and data.get('description') else '',
    })
    job = running_job(lambda j: j['kind'] == 'upload' and j.get('manifest') == rel(manifest))
    info.update({'uploading': bool(job), 'uploading_mode': job.get('mode') if job else None})
    return info


def batch_dirs(profile):
    base = profile['outputs']
    dirs = []
    for day in sorted(base.glob('[0-9][0-9][0-9][0-9]-*'), reverse=True):
        for d in [day, *sorted(day.glob('batch-*'))]:
            if any(d.glob('story-*')) or (d / 'production.log').exists():
                dirs.append(d)
    for archived in sorted(base.glob('archive-*/*')):
        if any(archived.glob('story-*')):
            dirs.append(archived)
    return dirs


def batches(profile):
    jobs = {j.get('batch_dir'): j for j in load_jobs() if j['kind'] == 'generate'}
    result = []
    for d in batch_dirs(profile):
        r = rel(d)
        stories = [story_info(s) for s in sorted(d.glob('story-*')) if s.is_dir()]
        job = jobs.get(r)
        status, code = job_status(job) if job else (None, None)
        log = d / 'production.log'
        request = d / REQUEST_FILE
        last = max((p.stat().st_mtime for p in own_files(d)), default=d.stat().st_mtime)
        if not status:
            if stories and all(s.get('title') for s in stories):
                status = 'done'
            elif log.exists() and time.time() - last < 900:
                status = 'running'
            else:
                status = 'stopped'
        # A UI job in automatic mode only knows 'otomatis'; the log says which provider ran.
        agent = (job or {}).get('agent')
        if agent in (None, '', 'otomatis'):
            agent = agent_from_log(log) or agent
        result.append({
            'path': r, 'name': d.name if d.name.startswith('batch-') else r,
            'archived': r.startswith('outputs/archive-'),
            'agent': agent,
            'model': model_from_log(log) or (job or {}).get('model') or None,
            'started': (job or {}).get('started'),
            'updated': dt.datetime.fromtimestamp(last, ZONE).isoformat(timespec='seconds'),
            'status': status, 'exit_code': code,
            'log': tail(ROOT / job['log']) if job and status in ('failed', 'stopped') else '',
            'skill_log': tail(d / 'skill-usage.log', 30) if (d / 'skill-usage.log').is_file() else '',
            'stories': stories,
            'request': request.read_text(encoding='utf-8').strip() if request.is_file() else '',
        })
    return result


def own_files(d):
    """Files of one batch; a day folder must not count its batch-* subfolders.

    Hidden files are skipped: Finder writes .DS_Store when a folder is opened, which made a dead batch look running."""
    for p in d.rglob('*'):
        parts = p.relative_to(d).parts
        if p.is_file() and not parts[-1].startswith('.') and not any(part.startswith('batch-') for part in parts[:-1]):
            yield p


# run_daily's automatic mode writes `Provider: <name> (<model or default>)` before each row it tries.
PROVIDER_LINE = re.compile(r'^Provider: (\S+ \(.+\))$', re.M)


def agent_from_log(log):
    """The agent of a manual run; for an automatic run the provider that ran last, else 'otomatis'."""
    try:
        with log.open(encoding='utf-8', errors='replace') as f:
            first = f.readline()
    except OSError:
        return None
    if not first.startswith('Agent:'):
        return None
    agent = first.split(':', 1)[1].strip()
    if agent != 'otomatis':
        return agent
    try:
        st = log.stat()
        key = ('provider', str(log), st.st_mtime, st.st_size)
        if key not in _cache:
            found = PROVIDER_LINE.findall(log.read_text(encoding='utf-8', errors='replace'))
            _cache[key] = found[-1] if found else agent
        return _cache[key]
    except OSError:
        return agent


def model_from_log(log):
    try:
        lines = log.read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError:
        return None
    attempts = [line.split(':', 1)[1].strip() for line in lines if line.startswith('Model diminta:')]
    if attempts:
        return attempts[-1]
    found = [line.split(':', 1)[1].strip() for line in lines if line.startswith('Model:')]
    return found[0] if found and found[0] != 'default' else None


def uploads_log(profile):
    out = []
    for job in reversed(load_jobs()):
        if job['kind'] != 'upload' or profiles.owner(ROOT / job['manifest']) != profile['name']:
            continue
        status, code = job_status(job)
        out.append({'manifest': job['manifest'], 'mode': job['mode'], 'status': status, 'exit_code': code,
                    'started': job['started'], 'log': tail(ROOT / job['log'], 6)})
    return out[:10]


# ---------- models ----------

_models = {}  # agent -> (time, list)
_models_lock = threading.Lock()
_instagram_lock = threading.Lock()  # one caption-file write + job start at a time


def list_models(agent):
    """Models offered for one agent; an empty list means only its default."""
    if agent == 'claude':
        return CLAUDE_MODELS
    command = {'codex': ['codex', 'debug', 'models'], 'opencode': ['opencode', 'models'],
               'devin': ['devin', 'models', 'list', '--format', 'json', '--process-model', 'in-process']}[agent]
    with _models_lock:
        devin_accounts = accounts.list_accounts('devin') if agent == 'devin' else []
        cache_key = (agent, tuple(a['name'] for a in devin_accounts)) if agent == 'devin' else agent
        cached = _models.get(cache_key)
        if cached and time.time() - cached[0] < MODELS_TTL:
            return cached[1]
        try:
            env = store.environ()
            if agent == 'devin':
                found = []
                for account in devin_accounts:
                    child_env = {**env, **accounts.account_env('devin', account)}
                    try:
                        result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=30,
                                                stdin=subprocess.DEVNULL, env=child_env)
                    except (OSError, subprocess.SubprocessError):
                        continue
                    if result.returncode:
                        continue
                    try:
                        catalog = json.loads(result.stdout)
                        found = list(dict.fromkeys(v['model_uid'] for family in catalog['families']
                                                   for v in family['variants']
                                                   if isinstance(v.get('model_uid'), str)
                                                   and store.MODEL.fullmatch(v['model_uid'])))
                    except (ValueError, KeyError, TypeError):
                        continue
                    if found:
                        break
            else:
                out = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=90,
                                     stdin=subprocess.DEVNULL, env=env).stdout
            if agent == 'codex':
                catalog = json.loads(out[out.index('{'):])['models']
                found = [m['slug'] for m in sorted(catalog, key=lambda m: m.get('priority', 99))
                         if m.get('visibility') == 'list']
            elif agent == 'opencode':
                found = [line.strip() for line in out.splitlines() if '/' in line and store.MODEL.match(line.strip())]
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            found = []
        # A failed listing is retried sooner than a good one.
        _models[cache_key] = (time.time() if found else time.time() - MODELS_TTL + 60, found)
        return found


def models_for(choice):
    """choice: a built-in agent or 'provider:<name>'."""
    if choice.startswith('provider:'):
        return store.provider(choice.split(':', 1)[1])['models']
    if choice not in AGENTS:
        raise ValueError('Agent tidak valid')
    return list_models(choice)


def provider_list():
    return [{'name': p['name'], 'label': p['label'], 'type': p['type'], 'models': p['models']}
            for p in store.describe_providers()]


def save_provider(data):
    store.save_provider(str(data.get('name', '')).strip(), data)


# ---------- scheduler ----------

def scheduler_enabled():
    return bool((read_json(SCHEDULER) or {}).get('enabled'))


def scheduler_info(profile):
    today = now().date().isoformat()

    def due_now(p):
        at = now().replace(hour=int(p['hour']), minute=int(p['minute']), second=0, microsecond=0)
        return now() >= at and (read_json(p['outputs'] / 'scheduler-state.json') or {}).get('date') != today

    auto = [p for p in profiles.all_profiles() if p['auto']]
    last = read_json(profile['outputs'] / 'scheduler-state.json') or {}
    return {'state': 'running' if scheduler_enabled() else 'stopped', 'here': SCHEDULER_HERE, 'current': daily.current,
            'last': last, 'order': ' → '.join(map(order.label, order.load()[0])),
            'auto': profile['auto'], 'hour': int(profile['hour']), 'minute': int(profile['minute']),
            'due_now': due_now(profile), 'auto_profiles': [p['label'] for p in auto],
            'runs_immediately': [p['label'] for p in auto if due_now(p)]}


def scheduler_action(action):
    SCHEDULER.parent.mkdir(parents=True, exist_ok=True)
    tmp = SCHEDULER.with_suffix('.tmp')
    tmp.write_text(json.dumps({'enabled': action == 'start'}), encoding='utf-8')
    os.replace(tmp, SCHEDULER)


# ---------- actions ----------

def generate(profile, agent, count, request='', model=''):
    """agent: a built-in agent, 'provider:<name>', or 'auto' to follow the saved provider order."""
    agent, model = str(agent or ''), str(model or '').strip()
    provider = agent.split(':', 1)[1] if agent.startswith('provider:') else None
    auto = agent == 'auto'
    if not (provider or auto or agent in AGENTS) or count not in (1, 3):
        raise ValueError('Agent atau jumlah tidak valid')
    if auto:
        if model:
            raise ValueError('Mode otomatis memakai model dari urutan provider')
        agent = 'otomatis'
    elif provider:
        custom = store.provider(provider)
        model = model or custom['models'][0]
        if model not in custom['models']:
            raise ValueError('Model tidak terdaftar di provider ini')
    elif model and not store.MODEL.match(model):
        raise ValueError('Nama model tidak valid')
    request = str(request or '').strip()
    if len(request) > REQUEST_MAX:
        raise ValueError(f'Prompt terlalu panjang (maks {REQUEST_MAX} karakter)')
    if running_job(lambda j: j['kind'] == 'generate'):
        raise ValueError('Masih ada produksi yang berjalan; tunggu selesai dulu')
    stamp = now()
    batch = f'ui-{provider or agent}-{stamp:%H%M%S}'
    batch_dir = profile['outputs'] / stamp.date().isoformat() / f'batch-{batch}'
    command = [sys.executable, '-u', 'scripts/run_daily.py', '--date', stamp.date().isoformat(), '--profile', profile['name'],
               '--batch', batch]
    command += ['--provider', provider] if provider else [] if auto else ['--agent', agent]
    command += (['--model', model] if model else []) + (['--single'] if count == 1 else [])
    if request:
        # A file keeps the text out of the process list and records it next to the result.
        batch_dir.mkdir(parents=True, exist_ok=True)
        (batch_dir / REQUEST_FILE).write_text(request + '\n', encoding='utf-8')
        command += ['--request-file', rel(batch_dir / REQUEST_FILE)]
    return start_job('generate', command, batch_dir / 'ui-run.log', agent=provider or agent, model=model, count=count,
                     batch_dir=rel(batch_dir), profile=profile['name'])


def upload(profile, manifest_rel, mode, caption=None):
    flags = {'private': ['--private-test'], 'schedule': [], 'public': ['--public-now']}
    if mode not in flags and mode not in ('tiktok', 'tiktok-post', 'instagram', 'instagram-test', 'instagram-check'):
        raise ValueError('Mode upload tidak valid')
    manifest = inside_outputs(manifest_rel)
    if manifest.name != 'manifest.json' or not manifest.is_file():
        raise ValueError('Manifest tidak ditemukan')
    if profiles.owner(manifest) != profile['name']:
        raise ValueError(f'Video ini bukan milik profile {profile["label"]}')
    if mode in ('tiktok', 'tiktok-post'):
        return upload_tiktok(profile, manifest, manifest_rel, mode == 'tiktok-post')
    if mode == 'instagram-check':
        return check_instagram(profile, manifest, manifest_rel)
    if mode in ('instagram', 'instagram-test'):
        return upload_instagram(profile, manifest, manifest_rel, caption, mode == 'instagram-test')
    if not profile['channel_id'] or not profile['token'].exists():
        raise ValueError(f'Profile {profile["label"]} belum diotorisasi; jalankan youtube_auth.py --profile {profile["name"]}')
    if any(part.startswith('archive-') for part in Path(manifest_rel).parts):
        raise ValueError('Video arsip tidak bisa diunggah dari sini')
    state = manifest.with_name('private-test-state.json' if mode == 'private' else 'upload-state.json')
    if state.exists():
        raise ValueError(f'{state.name} sudah ada; video ini sudah pernah diunggah')
    if running_job(lambda j: j['kind'] == 'upload' and j.get('manifest') == manifest_rel):
        raise ValueError('Upload video ini sedang berjalan')
    if mode == 'schedule':
        publish = (read_json(manifest) or {}).get('publish_at', '')
        try:
            when = dt.datetime.fromisoformat(publish.replace('Z', '+00:00'))
        except ValueError:
            raise ValueError('publish_at di manifest tidak valid')
        if when <= dt.datetime.now(dt.timezone.utc):
            raise ValueError(f'Jadwal {publish} sudah lewat; pilih private atau public')
    command = [sys.executable, '-u', 'scripts/upload_youtube.py', '--profile', profile['name'], *flags[mode], manifest_rel]
    then = None
    if mode != 'private' and tiktok_browser.auto_post(profile):
        # The TikTok worker posts it at the YouTube time (now for public).
        then = [sys.executable, '-u', 'scripts/tiktok_browser.py', 'queue', '--profile', profile['name'],
                *(['--now'] if mode == 'public' else []), manifest_rel]
    return start_job('upload', command, manifest.with_name('ui-upload.log'), then=then, manifest=manifest_rel, mode=mode,
                     profile=profile['name'])


def tiktok_linked(profile):
    return bool(tiktok_browser.linked_username(profile))


def tiktok_worker():
    """Worker status per profile and the reason it is unreachable; the status holds no session data."""
    try:
        return tiktok_browser.call('/status', timeout=2).get('profiles') or {}, None
    except ValueError as error:
        return {}, str(error)


def tiktok_worker_profile(profile):
    """This profile's worker status; raises ValueError while the worker is unreachable."""
    return (tiktok_browser.call('/status', timeout=2).get('profiles') or {}).get(profile['name']) or {}


def tiktok_info(profile, worker, error):
    linked = tiktok_browser.linked_username(profile)
    status = worker.get(profile['name']) or {}
    login = status.get('login') or {}
    pending = login.get('username') if login.get('status') == 'awaiting_confirm' and login.get('username') != linked else None
    return {'linked': bool(linked), 'username': linked, 'pending': pending, 'auto_post': tiktok_browser.auto_post(profile), 'session': bool(status.get('session')),
            'running': status.get('running'), 'manifest': status.get('manifest'), 'worker_error': error,
            'screen': store.setting('TIKTOK_SCREEN_URL'),
            'login': {'status': login.get('status'), 'message': login.get('message', '')} if login else None}


def upload_tiktok(profile, manifest, manifest_rel, post=False):
    if not tiktok_linked(profile):
        raise ValueError(f'TikTok {profile["label"]} belum terhubung; login dan konfirmasi akun di kartu TikTok')
    if any(part.startswith('archive-') for part in Path(manifest_rel).parts):
        raise ValueError('Video arsip tidak bisa diunggah dari sini')
    if manifest.with_name(tiktok.STATE_FILE).exists():
        raise ValueError('Video ini sudah dikirim sebagai draft lewat TikTok API lama; periksa inbox TikTok dulu')
    state = tiktok_browser.read_state(manifest)
    if state and state.get('status') not in tiktok_browser.RETRYABLE:
        raise ValueError(tiktok_browser.REFUSED.get(state.get('status'), 'Status TikTok video ini tidak terbaca; periksa dulu'))
    if tiktok_worker_profile(profile).get('running'):
        raise ValueError('Browser TikTok profil ini masih dipakai; selesaikan atau tutup browsernya dulu')
    # post: publish to Everyone now, as the automatic post would, instead of stopping before Post.
    tiktok_browser.call('/prepare', {'profile': profile['name'], 'manifest': manifest_rel, **({'post': True} if post else {})})


def confirm_tiktok(profile, username):
    login = tiktok_worker_profile(profile).get('login') or {}
    if not username or login.get('status') != 'awaiting_confirm' or login.get('username') != username:
        raise ValueError('Akun TikTok ini belum terbaca dari browser; login dulu')
    linked = profiles.raw(profile['name']).get('tiktok') or {}
    profiles.update(profile['name'], tiktok={**linked, 'browser_username': username})


def set_tiktok_auto(profile, enabled):
    """Post YouTube uploads to TikTok too, at the YouTube time, through the TikTok worker."""
    if enabled and not tiktok_linked(profile):
        raise ValueError('TikTok belum terhubung untuk profil ini; login dan konfirmasi akun dulu')
    linked = profiles.raw(profile['name']).get('tiktok') or {}
    profiles.update(profile['name'], tiktok={**linked, 'auto_post': bool(enabled)})


def disconnect_tiktok(profile):
    tiktok_browser.call('/disconnect', {'profile': profile['name']})
    # Old API data stays in place (migration); only the browser link goes.
    linked = {k: v for k, v in (profiles.raw(profile['name']).get('tiktok') or {}).items() if k != 'browser_username'}
    profiles.update(profile['name'], tiktok=linked or None)


def tiktok_video_state(profile, manifest_rel, action):
    """After the owner checked TikTok: mark the video as posted, or set its state aside to prepare it again."""
    manifest = inside_outputs(manifest_rel)
    if manifest.name != 'manifest.json' or not manifest.is_file():
        raise ValueError('Manifest tidak ditemukan')
    if profiles.owner(manifest) != profile['name']:
        raise ValueError(f'Video ini bukan milik profile {profile["label"]}')
    state = tiktok_browser.read_state(manifest)
    if not state:
        raise ValueError('Tidak ada status TikTok untuk video ini')
    job = tiktok_worker_profile(profile)
    if job.get('running') == 'prepare' and job.get('manifest') == manifest_rel:
        raise ValueError('Penyiapan TikTok video ini masih berjalan; tutup browsernya dulu')
    status = state.get('status')
    if status in ('published_by_user', 'published'):
        raise ValueError('Video ini sudah ditandai terbit di TikTok')
    if action == 'published':
        if status not in ('uploading', 'ready', 'closed', 'uncertain', 'posting'):
            raise ValueError('Video ini belum pernah diunggah ke TikTok')
        tiktok_browser.write_state(manifest, 'published_by_user', 'Ditandai terbit oleh pemilik setelah memeriksa TikTok',
                                   username=state.get('username'))
        return
    stamp = dt.datetime.now(ZONE).strftime('%Y%m%d-%H%M%S')
    path = manifest.with_name(tiktok_browser.STATE_FILE)
    backup, n = path.with_name(f'tiktok-browser-state.cleared-{stamp}.json'), 1
    while backup.exists():
        n += 1
        backup = path.with_name(f'tiktok-browser-state.cleared-{stamp}-{n}.json')
    path.rename(backup)


def instagram_linked(profile):
    return bool((profile.get('instagram') or {}).get('account_id')) and instagram.token_info(profile) is not None


def instagram_info(profile):
    """Instagram card data; token_info gives only the expiry, never the token."""
    linked = profile.get('instagram') or {}
    token = instagram.token_info(profile) if instagram.token_path(profile).exists() else None
    return {'linked': instagram_linked(profile), 'username': linked.get('username') or '',
            'candidates': [{k: str(c.get(k) or '') for k in ('account_id', 'username', 'page')}
                           for c in linked.get('candidates') or []] if not linked.get('account_id') else [],
            'expires_at': token['expires_at'] if token else None, 'expires_soon': bool(token and token['expires_soon']),
            'expired': bool(token and token['expired']), 'auth': auth_status(profile['name'], 'instagram')}


def upload_instagram(profile, manifest, manifest_rel, caption, test):
    if not instagram_linked(profile):
        raise ValueError(f'Instagram {profile["label"]} belum login atau akun belum dipilih')
    info = instagram.token_info(profile)
    if not info or info['expired']:
        raise ValueError('Token Instagram sudah kedaluwarsa; login ulang')
    if any(part.startswith('archive-') for part in Path(manifest_rel).parts):
        raise ValueError('Video arsip tidak bisa diunggah dari sini')
    state = manifest.with_name(instagram.STATE_FILE)
    if not test and state.exists():
        status = instagram_state(state).get('status')
        if status != 'failed':
            raise ValueError(f'Status Instagram video ini sudah ada ({status or "tidak terbaca"}); periksa dulu')
    if caption is not None:
        caption = str(caption)
        if not caption.strip():
            raise ValueError('Caption Instagram kosong')
        if len(caption) > instagram.CAPTION_LIMIT:
            raise ValueError(f'Caption Instagram lebih dari {instagram.CAPTION_LIMIT} karakter')
    # Held from the running-job check to job start so two requests cannot swap captions.
    with _instagram_lock:
        if running_job(lambda j: j['kind'] == 'upload' and j.get('manifest') == manifest_rel):
            raise ValueError('Upload video ini sedang berjalan')
        return _start_instagram(profile, manifest, manifest_rel, caption, test)


def _start_instagram(profile, manifest, manifest_rel, caption, test):
    command = [sys.executable, '-u', 'scripts/instagram.py', 'publish', '--profile', profile['name']]
    command += ['--dry-run'] if test else []
    if caption is not None:
        # A file keeps the caption out of the process list.
        caption_file = manifest.with_name('instagram-caption.txt')
        caption_file.write_text(caption, encoding='utf-8')
        command += ['--caption-file', rel(caption_file)]
    command.append(manifest_rel)
    mode = 'instagram-test' if test else 'instagram'
    return start_job('upload', command, manifest.with_name('ui-instagram.log'), manifest=manifest_rel, mode=mode,
                     profile=profile['name'])


def instagram_state(path):
    """The publish state as a dict; anything unreadable or not an object is {} (never 'failed')."""
    state = read_json(path)
    return state if isinstance(state, dict) else {}


def uncertain_instagram(state):
    """The publish response was lost: the Reel may be live, only the container status can tell."""
    return state.get('status') == 'publishing' and not state.get('media_id') and bool(state.get('container_id'))


def check_instagram(profile, manifest, manifest_rel):
    """Run publish --check: reads the container status only and never calls media_publish."""
    if not instagram_linked(profile):
        raise ValueError(f'Instagram {profile["label"]} belum login atau akun belum dipilih')
    info = instagram.token_info(profile)
    if not info or info['expired']:
        raise ValueError('Token Instagram sudah kedaluwarsa; login ulang')
    if any(part.startswith('archive-') for part in Path(manifest_rel).parts):
        raise ValueError('Video arsip tidak bisa diperiksa dari sini')
    if not uncertain_instagram(instagram_state(manifest.with_name(instagram.STATE_FILE))):
        raise ValueError('Status Instagram video ini tidak perlu diperiksa')
    if running_job(lambda j: j['kind'] == 'upload' and j.get('manifest') == manifest_rel):
        raise ValueError('Upload video ini sedang berjalan')
    command = [sys.executable, '-u', 'scripts/instagram.py', 'publish', '--profile', profile['name'], '--check',
               manifest_rel]
    return start_job('upload', command, manifest.with_name('ui-instagram.log'), manifest=manifest_rel,
                     mode='instagram-check', profile=profile['name'])


def clear_instagram_state(profile, manifest_rel):
    """Set aside a stuck or failed publish state after the owner checked Instagram; never a published one.

    The state is renamed to a timestamped backup, so the container ID stays available for a later check."""
    manifest = inside_outputs(manifest_rel)
    if manifest.name != 'manifest.json' or not manifest.is_file():
        raise ValueError('Manifest tidak ditemukan')
    if profiles.owner(manifest) != profile['name']:
        raise ValueError(f'Video ini bukan milik profile {profile["label"]}')
    if any(part.startswith('archive-') for part in Path(manifest_rel).parts):
        raise ValueError('Video arsip tidak bisa diubah dari sini')
    state = manifest.with_name(instagram.STATE_FILE)
    if not state.exists():
        raise ValueError('Tidak ada status Instagram untuk video ini')
    if running_job(lambda j: j['kind'] == 'upload' and j.get('manifest') == manifest_rel):
        raise ValueError('Upload video ini sedang berjalan')
    try:
        with instagram.video_lock(manifest):
            if instagram_state(state).get('status') == 'published':
                raise ValueError('Reel ini sudah tayang; statusnya tidak bisa dihapus')
            stamp = dt.datetime.now(ZONE).strftime('%Y%m%d-%H%M%S')
            backup = state.with_name(f'instagram-upload-state.cleared-{stamp}.json')
            n = 1
            while backup.exists():
                n += 1
                backup = state.with_name(f'instagram-upload-state.cleared-{stamp}-{n}.json')
            state.rename(backup)
    except SystemExit as error:  # the lock is held by a running publish
        raise ValueError(str(error)) from None


def set_auto(profile, on):
    if on and not (profile['channel_id'] and profile['token'].exists()):
        raise ValueError(f'Profile {profile["label"]} belum diotorisasi; jalankan youtube_auth.py --profile {profile["name"]}')
    profiles.update(profile['name'], auto=bool(on))


CATEGORIES = {'1': 'Film & Animation', '10': 'Music', '17': 'Sports', '19': 'Travel & Events', '20': 'Gaming',
              '22': 'People & Blogs', '23': 'Comedy', '24': 'Entertainment', '25': 'News & Politics',
              '26': 'Howto & Style', '27': 'Education', '28': 'Science & Technology'}


def profile_fields(data, name):
    """Fields the add/edit form controls; everything else in a profile is left as it is."""
    topic = str(data.get('topic', '')).strip()
    if not topic:
        raise ValueError('Niche (topic) wajib diisi')
    category = str(data.get('category_id', '28'))
    if category not in CATEGORIES:
        raise ValueError('Kategori tidak valid')
    try:
        hour, minute = (int(x) for x in str(data.get('time', '08:00')).split(':'))
    except ValueError:
        raise ValueError('Jam produksi tidak valid')
    return {'label': str(data.get('label', '')).strip() or name, 'topic': topic,
            'language': str(data.get('language', '')).strip() or 'Indonesian', 'brief': str(data.get('brief', '')).strip(),
            'category_id': category, 'language_code': str(data.get('language_code', '')).strip() or 'id',
            'elevenlabs_voice_id': str(data.get('elevenlabs_voice_id', '')).strip(),
            'slots': [str(x).strip() for x in data.get('slots', [])], 'hour': hour, 'minute': minute}


def create_profile(data):
    name = profiles.check_name(str(data.get('name', '')).strip())
    profiles.create(name, {**profile_fields(data, name), 'channel_id': '', 'auto': False})
    return profiles.load(name)


def save_settings(values):
    if not isinstance(values, dict):
        raise ValueError('Pengaturan tidak valid')
    agent = values.get('AUTOMATION_AGENT')
    if agent and agent not in AGENTS:
        raise ValueError('Agent tidak valid')
    store.save_settings(values)


def order_info():
    """order.describe(); 'default' is also true while no order was ever saved."""
    info = order.describe()
    return {**info, 'default': info['default'] or order.KEY not in store.saved()}


def save_order(rows):
    order.save(rows)
    return order_info()


def delete_profile(profile):
    # Only a profile that never authorized and never produced anything; others are edited by hand.
    if profile['channel_id'] or profile['token'].exists() or tiktok_linked(profile) or \
            tiktok_browser.has_session(profile['name']) or instagram.token_path(profile).exists():
        raise ValueError('Channel yang sudah login tidak bisa dihapus dari UI')
    if profile['outputs'].exists() and any(profile['outputs'].iterdir()):
        raise ValueError('Profile ini sudah punya hasil produksi; hapus manual jika memang perlu')
    profiles.delete(profile['name'])


def start_auth(profile, platform='youtube'):
    if running_job(lambda j: j['kind'] == 'auth'):
        raise ValueError('Login lain masih berjalan; selesaikan atau tunggu 5 menit')
    log = OUTPUTS / 'ui-auth' / f'{profile["name"]}-{platform}.log'
    if platform == 'tiktok':
        # The worker opens the browser; the owner watches it on the screen URL (noVNC in the container).
        tiktok_browser.call('/login', {'profile': profile['name']})
        return None
    if platform == 'instagram':
        if not instagram.configured():
            raise ValueError('Isi Meta app ID dan secret Instagram di Pengaturan dulu')
        instagram.redirect_uri()  # rejects an invalid port before a login is started
        command = [sys.executable, '-u', 'scripts/instagram.py', 'auth', '--profile', profile['name']]
        return start_job('auth', command, log, profile=profile['name'], platform='instagram')
    if platform != 'youtube':
        raise ValueError('Platform tidak valid')
    if not profile['oauth_client'].exists():
        raise ValueError(f'credentials/{profile["oauth_client"].name} tidak ada')
    command = [sys.executable, '-u', 'scripts/youtube_auth.py', '--profile', profile['name']]
    return start_job('auth', command, log, profile=profile['name'], platform='youtube')


def auth_status(name, platform):
    job = next((j for j in reversed(load_jobs()) if j['kind'] == 'auth' and j.get('profile') == name
                and j.get('platform', 'youtube') == platform), None)
    if not job:
        return None
    status, code = job_status(job)
    text = '\n'.join(job_output(job).splitlines()[-40:])
    url = re.search(r'https://(?:accounts\.google\.com|www\.tiktok\.com|www\.facebook\.com)/\S+', text)
    lines = [l for l in text.splitlines() if not l.startswith(('$ ', EXIT_MARK, 'Please visit'))]
    return {'status': status, 'exit_code': code, 'url': url.group(0) if url and status == 'running' else None,
            'log': '\n'.join(lines[-4:])}


# ---------- agent accounts ----------

ANSI = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
# codex 0.180.0 `login --device-auth` prints (with colour codes), URL and code on their own indented lines:
#   1. Open this link in your browser and sign in to your account
#      https://auth.openai.com/codex/device
#   2. Enter this one-time code (expires in 15 minutes)
#      L1VC-INZ9M
CODEX_LOGIN_URL = re.compile(r'https://auth\.openai\.com/\S+')
CODEX_LOGIN_CODE = re.compile(r'\b[A-Z0-9]{4}-[A-Z0-9]{4,5}\b')
# devin `auth login --force-manual-token-flow` prints
#   Visit https://app.devin.ai/auth/cli/continue?... to sign in, then copy the code and paste it below.
# and waits for the owner to paste the code from that page (sent with submit_login_code).
DEVIN_LOGIN_URL = re.compile(r'https://app\.devin\.ai/auth/cli/\S+')
LOGIN_AGENTS = {'codex': accounts.codex_home, 'devin': accounts.devin_home}


def start_account_login(data):
    agent = str(data.get('agent') or 'codex')
    name = str(data.get('name', '')).strip()
    label = str(data.get('label', '')).strip()
    if agent not in LOGIN_AGENTS:
        raise ValueError('Agent tidak valid')
    if running_job(lambda j: j['kind'] == 'agent-login'):
        raise ValueError('Login akun lain masih berjalan')
    LOGIN_AGENTS[agent](name)  # validates the name
    if any(a['name'] == name for a in accounts.list_accounts(agent)):
        raise ValueError('Akun sudah ada')
    command = [sys.executable, '-u', 'scripts/accounts.py', f'login-{agent}', '--name', name, '--label', label]
    return start_job('agent-login', command, OUTPUTS / 'ui-auth' / f'{agent}-{name}.log', agent=agent, account=name)


def account_login_status():
    """Latest Codex or Devin login; the URL (and Codex's one-time code) are only shown while it runs.
    Devin's code comes the other way: the owner types it in the UI."""
    job = next((j for j in reversed(load_jobs()) if j['kind'] == 'agent-login'), None)
    if not job:
        return None
    agent = job.get('agent', 'codex')
    status, _ = job_status(job)
    text = ANSI.sub('', job_output(job))
    running = status == 'running'
    url = (DEVIN_LOGIN_URL if agent == 'devin' else CODEX_LOGIN_URL).search(text) if running else None
    code = CODEX_LOGIN_CODE.search(text) if running and agent == 'codex' else None
    lines = [l.strip() for l in text.splitlines() if l.strip() and not l.startswith(('$ ', EXIT_MARK))]
    return {'status': status, 'agent': agent, 'account': job.get('account'), 'url': url.group(0) if url else None,
            'code': code.group(0) if code else None, 'log': '\n'.join(lines[-4:])}


def profile_list():
    worker, worker_error = tiktok_worker()
    return [{'name': p['name'], 'label': p['label'], 'topic': p['topic'], 'language': p['language'],
             'form': {k: p[k] for k in ('label', 'topic', 'brief', 'language', 'elevenlabs_voice_id', 'category_id',
                                       'language_code', 'slots', 'hour', 'minute')},
             'auto': p['auto'], 'channel_id': p['channel_id'], 'authorized': bool(p['channel_id']) and p['token'].exists(),
             'auth': auth_status(p['name'], 'youtube'),
             'tiktok': tiktok_info(p, worker, worker_error),
             'instagram': instagram_info(p)}
            for p in profiles.all_profiles()]


def instagram_redirect():
    try:
        return instagram.redirect_uri()
    except ValueError as error:
        return str(error)


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    server_version = 'NewsVideoUI'

    def log_message(self, fmt, *args):
        if not self.path.startswith('/api/state'):
            sys.stderr.write('%s %s\n' % (self.log_date_time_string(), fmt % args))

    def host_ok(self):
        # Reject other Host headers so a hostile page cannot reach this server via DNS rebinding.
        host = (self.headers.get('Host') or '').rsplit(':', 1)[0]
        return host in ('127.0.0.1', 'localhost')

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self.host_ok():
            return self.send_error(403)
        url = urlparse(self.path)
        if url.path == '/':
            body = PAGE.encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        if url.path == '/api/state':
            names = profiles.names()
            if not names:
                return self.send_json({'now': now().isoformat(timespec='seconds'), 'agents': AGENTS, 'profiles': [],
                                       'profile': None, 'categories': CATEGORIES, 'batches': [], 'uploads': [],
                                       'scheduler': None})
            try:
                profile = profiles.load(parse_qs(url.query).get('profile', [''])[0] or (names[0] if names else ''))
            except (ValueError, OSError, json.JSONDecodeError) as error:
                return self.send_json({'ok': False, 'error': str(error), 'profiles': profiles.names()}, 400)
            return self.send_json({'now': now().isoformat(timespec='seconds'), 'agents': AGENTS,
                                   'providers': provider_list(), 'profiles': profile_list(), 'profile': profile['name'], 'categories': CATEGORIES,
                                   'instagram_app': instagram.configured(),
                                   'batches': batches(profile), 'uploads': uploads_log(profile),
                                   'scheduler': scheduler_info(profile), 'accounts': accounts.describe(),
                                   'order': order_info()})
        if url.path == '/api/settings':
            return self.send_json({'ok': True, 'settings': store.describe(), 'agents': AGENTS,
                                   'providers': store.describe_providers(), 'provider_types': store.PROVIDER_TYPES,
                                   'instagram_redirect': instagram_redirect(),
                                   'accounts': accounts.describe(), 'order': order_info(),
                                   'account_login': account_login_status()})
        if url.path == '/api/models':
            try:
                return self.send_json({'ok': True, 'models': models_for(parse_qs(url.query).get('agent', [''])[0])})
            except ValueError as error:
                return self.send_json({'ok': False, 'error': str(error)}, 400)
        if url.path == '/favicon.ico':
            self.send_response(204)
            return self.end_headers()
        if url.path == '/media':
            return self.send_media(parse_qs(url.query).get('path', [''])[0])
        self.send_error(404)

    def do_POST(self):
        if not self.host_ok() or self.headers.get('X-Requested-With') != 'ui':
            return self.send_error(403)
        try:
            length = int(self.headers.get('Content-Length') or 0)
            data = json.loads(self.rfile.read(length) or b'{}')
            if self.path == '/api/profile/create':
                return self.send_json({'ok': True, 'profile': create_profile(data)['name']})
            if self.path == '/api/settings':
                save_settings(data.get('values'))
                return self.send_json({'ok': True})
            if self.path == '/api/provider/save':
                save_provider(data)
                return self.send_json({'ok': True})
            if self.path == '/api/provider/delete':
                store.delete_provider(str(data.get('name', '')))
                return self.send_json({'ok': True})
            if self.path == '/api/account/save':
                accounts.save_account(str(data.get('agent', '')), str(data.get('name', '')).strip(),
                                      str(data.get('label', '')), str(data.get('token', '')))
                return self.send_json({'ok': True})
            if self.path == '/api/account/delete':
                accounts.delete_account(str(data.get('agent', '')), str(data.get('name', '')))
                return self.send_json({'ok': True})
            if self.path == '/api/account/reorder':
                names = data.get('names')
                if not isinstance(names, list):
                    raise ValueError('Urutan akun tidak valid')
                accounts.reorder(str(data.get('agent', '')), [str(n) for n in names])
                return self.send_json({'ok': True})
            if self.path == '/api/account/clear-limit':
                accounts.clear_limit(str(data.get('agent', '')), str(data.get('name', '')))
                return self.send_json({'ok': True})
            if self.path == '/api/order/save':
                return self.send_json({'ok': True, 'order': save_order(data.get('rows'))})
            if self.path == '/api/order/clear-limit':
                order.clear(str(data.get('kind', '')), str(data.get('name', '')))
                return self.send_json({'ok': True, 'order': order_info()})
            if self.path == '/api/account/login':
                start_account_login(data)
                return self.send_json({'ok': True})
            if self.path == '/api/account/login-code':
                try:
                    accounts.submit_login_code(str(data.get('name', '')), str(data.get('code', '')))
                except OSError:
                    return self.send_json({'ok': False, 'error': 'Kode gagal dikirim ke login Devin'}, 400)
                return self.send_json({'ok': True})
            profile = profiles.load(str(data.get('profile', '')))
            if self.path == '/api/profile/update':
                profiles.update(profile['name'], **profile_fields(data, profile['name']))
                return self.send_json({'ok': True})
            if self.path == '/api/profile/delete':
                delete_profile(profile)
                return self.send_json({'ok': True})
            if self.path == '/api/auth':
                return self.send_json({'ok': True, 'job': start_auth(profile, data.get('platform', 'youtube'))})
            if self.path == '/api/generate':
                job = generate(profile, data.get('agent'), int(data.get('count', 1)), data.get('request', ''),
                               data.get('model', ''))
                return self.send_json({'ok': True, 'job': job})
            if self.path == '/api/upload':
                job = upload(profile, str(data.get('manifest', '')), data.get('mode'), data.get('caption'))
                return self.send_json({'ok': True, 'job': job})
            if self.path == '/api/tiktok/confirm':
                confirm_tiktok(profile, str(data.get('username', '')))
                return self.send_json({'ok': True})
            if self.path == '/api/tiktok/auto':
                set_tiktok_auto(profile, data.get('enabled') is True)
                return self.send_json({'ok': True})
            if self.path == '/api/tiktok/disconnect':
                disconnect_tiktok(profile)
                return self.send_json({'ok': True})
            if self.path in ('/api/tiktok/published', '/api/tiktok/clear-state'):
                tiktok_video_state(profile, str(data.get('manifest', '')), self.path.rsplit('/', 1)[1])
                return self.send_json({'ok': True})
            if self.path == '/api/instagram/select':
                if running_job(lambda j: j['kind'] == 'upload' and str(j.get('mode', '')).startswith('instagram')
                               and j.get('profile') == profile['name']):
                    raise ValueError('Publikasi Instagram masih berjalan; tunggu selesai dulu')
                if running_job(lambda j: j['kind'] == 'auth' and j.get('platform') == 'instagram'
                               and j.get('profile') == profile['name']):
                    raise ValueError('Login Instagram masih berjalan; tunggu selesai dulu')
                instagram.select_account(profile['name'], str(data.get('account_id', '')))
                return self.send_json({'ok': True})
            if self.path == '/api/instagram/disconnect':
                if running_job(lambda j: j['kind'] == 'upload' and str(j.get('mode', '')).startswith('instagram')
                               and j.get('profile') == profile['name']):
                    raise ValueError('Publikasi Instagram masih berjalan; tunggu selesai dulu')
                if running_job(lambda j: j['kind'] == 'auth' and j.get('platform') == 'instagram'
                               and j.get('profile') == profile['name']):
                    raise ValueError('Login Instagram masih berjalan; tunggu selesai dulu')
                instagram.disconnect(profile['name'])
                return self.send_json({'ok': True})
            if self.path == '/api/instagram/clear-state':
                clear_instagram_state(profile, str(data.get('manifest', '')))
                return self.send_json({'ok': True})
            if self.path == '/api/auto':
                set_auto(profile, data.get('on'))
                return self.send_json({'ok': True})
            if self.path == '/api/scheduler':
                action = data.get('action')
                if action not in ('start', 'stop'):
                    raise ValueError('Aksi scheduler tidak valid')
                scheduler_action(action)
                return self.send_json({'ok': True})
            self.send_error(404)
        except (ValueError, TypeError, json.JSONDecodeError, store.sqlite3.Error) as error:
            self.send_json({'ok': False, 'error': str(error)}, 400)

    def send_media(self, relpath):
        try:
            path = inside_outputs(relpath)
        except ValueError:
            return self.send_error(403)
        if not path.is_file() or path.suffix.lower() not in ('.mp4', '.jpg', '.jpeg', '.png'):
            return self.send_error(404)
        size = path.stat().st_size
        start, end = 0, size - 1
        match = re.match(r'bytes=(\d*)-(\d*)$', self.headers.get('Range', ''))
        if match and (match.group(1) or match.group(2)):
            if match.group(1):
                start = int(match.group(1))
                end = min(int(match.group(2)), size - 1) if match.group(2) else size - 1
            else:
                start = max(0, size - int(match.group(2)))
            if start > end:
                self.send_response(416)
                self.send_header('Content-Range', f'bytes */{size}')
                return self.end_headers()
            self.send_response(206)
            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        else:
            self.send_response(200)
        self.send_header('Content-Type', mimetypes.guess_type(path.name)[0] or 'application/octet-stream')
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Content-Length', str(end - start + 1))
        self.end_headers()
        with path.open('rb') as f:
            f.seek(start)
            remaining = end - start + 1
            try:
                while remaining > 0:
                    chunk = f.read(min(1 << 16, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass


PAGE = r'''<!doctype html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Studio Berita</title>
<style>
:root{--bg:#f4f3ef;--panel:#fff;--panel2:#f9f8f5;--ink:#18181b;--muted:#6f6d67;--line:#e6e3dc;--line2:#d9d5cc;--accent:#3555d6;--accent-soft:#e8edfd;--ok:#16803c;--ok-soft:#e3f4e8;--warn:#a85b00;--warn-soft:#fbf0dc;--bad:#c0362c;--bad-soft:#fbe6e3;--chip:#efede7;--yt:#e02b22;--tt:#111;--shadow:0 1px 2px rgba(20,18,12,.05),0 4px 16px rgba(20,18,12,.05)}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#121211;--panel:#1b1b19;--panel2:#20201d;--ink:#ecebe6;--muted:#9b978f;--line:#2c2b27;--line2:#3a3833;--accent:#8aa2ff;--accent-soft:#232a45;--ok:#4cc583;--ok-soft:#173023;--warn:#f0a83c;--warn-soft:#352812;--bad:#ff7a6e;--bad-soft:#3a1c19;--chip:#272623;--yt:#ff4d44;--tt:#f2f2f2;--shadow:none}}
:root[data-theme="dark"]{--bg:#121211;--panel:#1b1b19;--panel2:#20201d;--ink:#ecebe6;--muted:#9b978f;--line:#2c2b27;--line2:#3a3833;--accent:#8aa2ff;--accent-soft:#232a45;--ok:#4cc583;--ok-soft:#173023;--warn:#f0a83c;--warn-soft:#352812;--bad:#ff7a6e;--bad-soft:#3a1c19;--chip:#272623;--yt:#ff4d44;--tt:#f2f2f2;--shadow:none}
*{box-sizing:border-box}
[hidden]{display:none!important}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--ink);font:14.5px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,sans-serif;-webkit-font-smoothing:antialiased}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
svg{width:16px;height:16px;flex:none;vertical-align:-3px}
.top{position:sticky;top:0;z-index:5;background:color-mix(in srgb,var(--bg) 86%,transparent);backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);border-bottom:1px solid var(--line)}
.top-in{max-width:1120px;margin:0 auto;padding:12px 16px;display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between}
.brand{display:flex;gap:10px;align-items:center}
.logo{width:34px;height:34px;border-radius:10px;display:grid;place-items:center;color:#fff;background:linear-gradient(135deg,var(--accent),#7b4fd6)}
.logo svg{width:18px;height:18px}
.brand h1{font-size:16px;margin:0;line-height:1.2}
.brand small{color:var(--muted);font-size:12px}
.top-actions{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
main{max-width:1120px;margin:0 auto;padding:20px 16px 72px;display:grid;gap:20px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:18px;box-shadow:var(--shadow);min-width:0}
.card-head{display:flex;flex-wrap:wrap;gap:8px;align-items:center;justify-content:space-between;margin-bottom:14px}
.card-head h3{margin:0;font-size:15px;display:flex;gap:8px;align-items:center}
.sec-title{display:flex;align-items:baseline;justify-content:space-between;margin:8px 2px -8px}
.sec-title h2{font-size:13px;text-transform:uppercase;letter-spacing:.07em;color:var(--muted);margin:0}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:20px}
.row{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.stack{display:grid;gap:10px}
select,button,input,textarea{font:inherit;color:var(--ink)}
select,input,textarea{border-radius:9px;border:1px solid var(--line2);background:var(--panel);padding:8px 11px;min-height:38px}
select:focus,input:focus,textarea:focus,button:focus-visible{outline:2px solid color-mix(in srgb,var(--accent) 45%,transparent);outline-offset:1px}
button,.btn{display:inline-flex;gap:6px;align-items:center;justify-content:center;min-height:36px;padding:7px 13px;border-radius:9px;border:1px solid var(--line2);background:var(--panel);cursor:pointer;font-weight:500;white-space:nowrap;text-decoration:none!important;color:var(--ink)}
button:hover:not(:disabled),.btn:hover{background:var(--panel2);border-color:var(--muted)}
.primary{background:var(--accent)!important;border-color:var(--accent)!important;color:#fff!important;font-weight:600}
.primary:hover:not(:disabled){filter:brightness(1.08)}
.danger{color:var(--bad);border-color:color-mix(in srgb,var(--bad) 40%,var(--line2))}
.ghost{border-color:transparent;background:transparent}
.sm{min-height:30px;padding:4px 10px;font-size:13px;border-radius:8px}
button:disabled{opacity:.45;cursor:not-allowed}
.muted{color:var(--muted)}.small{font-size:13px}.xs{font-size:12px}
.ok{color:var(--ok)}.warn{color:var(--warn)}.bad{color:var(--bad)}
.pill{display:inline-flex;gap:5px;align-items:center;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:600;background:var(--chip);color:var(--muted);white-space:nowrap}
.pill.ok{background:var(--ok-soft);color:var(--ok)}.pill.warn{background:var(--warn-soft);color:var(--warn)}.pill.bad{background:var(--bad-soft);color:var(--bad)}.pill.info{background:var(--accent-soft);color:var(--accent)}
.pill svg{width:12px;height:12px;vertical-align:0}
.dot{width:8px;height:8px;border-radius:50%;background:currentColor;display:inline-block}
.dot.pulse{animation:pulse 1.4s ease-in-out infinite}
@keyframes pulse{50%{opacity:.35}}
.chan{display:flex;gap:8px;align-items:center;background:var(--panel);border:1px solid var(--line2);border-radius:10px;padding:0 4px 0 10px}
.chan select{border:0;min-height:34px;padding:4px 6px;background:transparent;font-weight:600;max-width:220px}
.chan select:focus{outline:0}
.clock{font-size:12px;color:var(--muted);padding:0 4px}
/* channel hero */
.hero{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.35fr);gap:18px;align-items:stretch}
.who{display:flex;gap:14px;align-items:flex-start;min-width:0}
.avatar{width:52px;height:52px;border-radius:14px;display:grid;place-items:center;font-size:22px;font-weight:700;color:#fff;flex:none;background:linear-gradient(135deg,#f08a3c,#d6366a)}
.who h2{margin:0;font-size:20px;line-height:1.25;word-break:break-word}
.eyebrow{font-size:11px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);font-weight:600}
.who .niche{margin:4px 0 8px;color:var(--muted);font-size:13px}
.platforms{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}
.plat{border:1px solid var(--line);border-radius:12px;padding:12px 14px;background:var(--panel2);display:grid;gap:8px;align-content:start;min-width:0}
.plat-name{display:flex;gap:8px;align-items:center;font-weight:600}
.plat-ico{width:24px;height:24px;border-radius:7px;display:grid;place-items:center;color:#fff}
.plat-ico svg{width:13px;height:13px}
.yt .plat-ico{background:var(--yt)}.tt .plat-ico{background:var(--tt);color:var(--panel)}.ig .plat-ico{background:linear-gradient(45deg,#f09433,#dc2743 55%,#bc1888)}
.ig-pick{display:grid;gap:6px}.ig-pick button{justify-content:flex-start;text-align:left}
.ig-note{font-size:12px;color:var(--muted)}.ig-note.warn{color:var(--warn)}.ig-note.bad{color:var(--bad)}
.ig-err{font-size:12px;color:var(--bad);margin-top:6px;word-break:break-word}
.more details.igbox[open]{flex-basis:100%}
.igcap{width:100%;min-height:130px;resize:vertical;font-size:13px;margin-top:8px}
.plat .status{font-size:13px;display:flex;gap:6px;align-items:center;flex-wrap:wrap;min-width:0}
.plat .id{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11px;color:var(--muted);word-break:break-all}
.auth-box{border-radius:10px;padding:10px;font-size:13px;display:grid;gap:8px}
.auth-box.wait{background:var(--warn-soft);color:var(--warn)}
.auth-box.fail{background:var(--bad-soft);color:var(--bad)}
.auth-box pre{margin:0;background:transparent;padding:0;max-height:90px;color:inherit}
/* form controls */
.field{display:grid;gap:5px;font-size:12.5px;color:var(--muted);font-weight:500}
.field select,.field input,.field textarea{width:100%;font-size:14.5px;font-weight:400;color:var(--ink)}
.make{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:12px;align-items:start}.make .wide{grid-column:1/-1}
.req{margin-bottom:12px}
.req textarea{resize:vertical}
.batch-req{margin:10px 18px 0;font-size:12.5px;color:var(--muted);white-space:pre-wrap;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
.note{display:flex;gap:8px;align-items:flex-start;font-size:12.5px;color:var(--muted);margin-top:12px}
.note svg{margin-top:2px}
/* switch */
.switch-row{display:flex;gap:12px;align-items:center;justify-content:space-between;padding:10px 0;border-top:1px solid var(--line)}
.switch-row:first-of-type{border-top:0;padding-top:0}
.switch-row .t{font-weight:600}
.switch-row .d{font-size:12.5px;color:var(--muted)}
.switch{position:relative;width:44px;min-width:44px;height:26px;min-height:26px;padding:0;border-radius:999px;border:0;background:var(--line2);transition:background .15s}
.switch::after{content:"";position:absolute;top:3px;left:3px;width:20px;height:20px;border-radius:50%;background:#fff;box-shadow:0 1px 3px rgba(0,0,0,.25);transition:transform .15s}
.switch[aria-checked="true"]{background:var(--ok)}
.switch[aria-checked="true"]::after{transform:translateX(18px)}
.switch:hover:not(:disabled){background:var(--muted)}.switch[aria-checked="true"]:hover:not(:disabled){background:var(--ok);filter:brightness(1.1)}
.facts{display:grid;grid-template-columns:auto 1fr;gap:4px 12px;font-size:12.5px;margin-top:8px;padding-top:10px;border-top:1px solid var(--line)}
.facts dt{color:var(--muted)}.facts dd{margin:0;min-width:0;word-break:break-word}
.alert{border-radius:10px;padding:9px 11px;font-size:12.5px;margin-top:10px}
.alert.warn{background:var(--warn-soft);color:var(--warn)}.alert.bad{background:var(--bad-soft);color:var(--bad)}
/* batches */
.batch{padding:0;overflow:hidden}
.batch-head{display:flex;flex-wrap:wrap;gap:8px 12px;align-items:center;padding:14px 18px;border-bottom:1px solid var(--line);background:var(--panel2)}
.batch-head b{font-size:14.5px}
.batch-head .upd{margin-left:auto}
.batch-body{padding:4px 18px}
.batch-body>.empty{padding:14px 0}
.batch>pre{margin:12px 18px 0}
.skill-log{margin:12px 18px 0;min-width:0}.skill-log pre{margin-top:8px}
.story{display:grid;grid-template-columns:128px minmax(0,1fr);gap:18px;padding:16px 0;border-top:1px solid var(--line)}
.story:first-child{border-top:0}
.story.compact{grid-template-columns:1fr;gap:6px}
.thumb{position:relative;width:128px;aspect-ratio:9/16;border-radius:10px;overflow:hidden;background:var(--chip);padding:0;border:0;display:block;min-height:0}
.thumb img{width:100%;height:100%;object-fit:cover;display:block}
.thumb .play{position:absolute;inset:auto 8px 8px auto;width:34px;height:34px;border-radius:50%;background:rgba(0,0,0,.6);color:#fff;display:grid;place-items:center;transition:transform .15s}
.thumb:hover .play{transform:scale(1.1)}
.thumb .play svg{width:14px;height:14px;margin-left:2px}
.thumb.none{display:grid;place-items:center;color:var(--muted);font-size:12px;text-align:center;padding:8px}
.story video{width:128px;aspect-ratio:9/16;border-radius:10px;background:#000;display:block}
.story.playing{grid-template-columns:240px minmax(0,1fr)}
.story.playing video{width:240px}
.story h3{margin:0 0 4px;font-size:15.5px;line-height:1.35}
.story .meta{font-size:12.5px;color:var(--muted)}
.pills{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px;align-items:center}
.pipe{display:flex;gap:3px;margin-top:10px;max-width:360px}
.pipe i{flex:1;height:5px;border-radius:3px;background:var(--line)}
.pipe i.on{background:var(--ok)}
.pipe-label{font-size:11.5px;color:var(--muted);margin-top:4px}
.actions{display:flex;flex-wrap:wrap;gap:10px 16px;margin-top:12px;align-items:center}
.act{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.act-label{font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);display:flex;gap:5px;align-items:center;margin-right:2px}
.act-label .plat-ico{width:18px;height:18px;border-radius:5px}
.act-label .plat-ico svg{width:10px;height:10px}
.more{display:flex;flex-wrap:wrap;gap:6px 16px;margin-top:10px}
details>summary{cursor:pointer;color:var(--muted);font-size:12.5px;list-style:none;display:inline-flex;gap:4px;align-items:center;user-select:none}
details>summary::-webkit-details-marker{display:none}
details>summary::before{content:"▸";font-size:10px;transition:transform .15s}
details[open]>summary::before{transform:rotate(90deg)}
details[open]{flex-basis:100%}
.sources{margin:6px 0 0;padding-left:18px}
.sources a{word-break:break-all}
pre{white-space:pre-wrap;word-break:break-word;background:var(--panel2);border:1px solid var(--line);border-radius:9px;padding:10px;font:12px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace;margin:8px 0 0;max-height:220px;overflow:auto}
.caption pre{font-family:inherit;font-size:13px}
.archive>summary{font-size:13px;margin:4px 2px 12px}
.archive .card{margin-bottom:12px}
/* uploads */
.ulist{display:grid}
.urow{display:grid;grid-template-columns:110px 92px minmax(0,1fr) auto;gap:10px;align-items:center;padding:10px 0;border-top:1px solid var(--line);font-size:13px}
.urow:first-child{border-top:0;padding-top:0}
.urow .path{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;color:var(--muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.urow details,.urow pre{grid-column:1/-1}
.urow pre{margin:0}
.empty{color:var(--muted);font-size:13px;text-align:center;padding:18px}
.blank{text-align:center;padding:40px 18px}
.blank h2{margin:10px 0 6px;font-size:18px}
/* toast + dialog */
#toast{position:fixed;right:16px;bottom:16px;max-width:min(420px,calc(100vw - 32px));background:var(--ink);color:var(--bg);padding:11px 15px;border-radius:11px;box-shadow:0 8px 30px rgba(0,0,0,.25);font-size:13.5px;opacity:0;transform:translateY(8px);pointer-events:none;transition:opacity .2s,transform .2s;z-index:20}
#toast.show{opacity:1;transform:none}
dialog{border:1px solid var(--line);border-radius:16px;background:var(--panel);color:var(--ink);padding:0;width:min(600px,calc(100vw - 32px));max-height:calc(100vh - 32px);box-shadow:0 20px 60px rgba(0,0,0,.25)}
dialog::backdrop{background:rgba(10,10,10,.45);backdrop-filter:blur(2px)}
.dlg-head{padding:18px 20px 0}
.dlg-head h3{margin:0;font-size:17px}
.dlg-head p{margin:4px 0 0;color:var(--muted);font-size:13px}
.form{display:grid;gap:14px;padding:16px 20px}
.form fieldset{border:0;margin:0;padding:0;display:grid;gap:10px}
.form legend{font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.07em;color:var(--muted);padding:0;margin-bottom:8px}
.two{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.three{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}
.set-row{display:flex;gap:6px;align-items:center}.set-row input,.set-row select{flex:1;min-width:0}
.prov{display:flex;gap:10px;align-items:center;justify-content:space-between;padding:10px 12px;border:1px solid var(--line);border-radius:11px}
.prov>div:first-child{min-width:0}.prov .xs{overflow-wrap:anywhere}
.prov-form{display:grid;gap:10px;padding:12px;border:1px dashed var(--line2);border-radius:11px}
code{font:12px ui-monospace,SFMono-Regular,Menlo,monospace;background:var(--chip);padding:1px 5px;border-radius:5px;word-break:break-all}
.dlg-foot{display:flex;justify-content:flex-end;gap:8px;padding:14px 20px;border-top:1px solid var(--line);background:var(--panel2);position:sticky;bottom:0}
/* Keep the settings form within the dialog even when labels or URLs are long. */
#setDlg{width:min(680px,calc(100vw - 32px));overflow:hidden}
#setForm{display:flex;flex-direction:column;max-height:calc(100dvh - 32px);min-width:0}
#setForm .dlg-head{flex:none;padding-bottom:14px;border-bottom:1px solid var(--line)}
#setBody{flex:1;min-height:0;min-width:0;overflow-y:auto;overflow-x:hidden;grid-template-columns:minmax(0,1fr);gap:20px;overscroll-behavior:contain}
#setBody fieldset,#setBody .field,#setBody .set-row,#setBody .prov-form{min-width:0;max-width:100%}
#setBody fieldset{grid-template-columns:minmax(0,1fr);gap:12px}
#setBody fieldset+fieldset{border-top:1px solid var(--line);padding-top:18px}
#setBody .xs{overflow-wrap:anywhere}
#setBody code{overflow-wrap:anywhere}
#setBody .set-row{flex-wrap:wrap}
#setBody .set-row input,#setBody .set-row select{width:0;min-width:0}
#orderBox .prov{flex-wrap:wrap;align-items:flex-start}
#orderBox .prov>div:first-child{flex:1 1 150px}
#orderBox .prov>.set-row{flex:2 1 310px;justify-content:flex-end}
#orderBox .prov>.set-row select{flex:1 1 160px;width:auto;min-width:120px}
#setForm .dlg-foot{position:static;flex:none}
@media (max-width:900px){.grid2,.hero{grid-template-columns:1fr}}
@media (max-width:640px){.platforms,.make,.two{grid-template-columns:1fr}.story,.story.playing{grid-template-columns:96px minmax(0,1fr);gap:12px}.thumb,.story video{width:96px}.story.playing{grid-template-columns:1fr}.story.playing video{width:100%;max-width:320px}.urow{grid-template-columns:1fr auto}.urow .path{grid-column:1/-1}.brand small{display:none}.chan select{max-width:150px}.batch-head .upd{margin-left:0;flex-basis:100%}}
</style>
</head>
<body>
<header class="top"><div class="top-in">
  <div class="brand"><div class="logo" data-i="film"></div><div><h1>Studio Berita</h1><small>Produksi video pendek multi-channel</small></div></div>
  <div class="top-actions">
    <label class="chan"><span class="muted xs">Channel</span><select id="profile" aria-label="Pilih channel"></select></label>
    <button id="editProfile" disabled>Edit profil</button>
    <button id="add"><span data-i="plus"></span>Channel</button>
    <button id="settings" aria-label="Pengaturan"><span data-i="gear"></span>Pengaturan</button>
    <span class="clock" id="clock"></span>
  </div>
</div></header>
<main>
<section class="card" id="channel"></section>
<div class="grid2" id="controls">
  <section class="card">
    <div class="card-head"><h3><span data-i="spark"></span>Buat video</h3></div>
    <div class="make">
      <label class="field">Agent<select id="agent"></select><span class="xs" id="acctHint"></span></label>
      <label class="field">Jumlah<select id="count"><option value="1">1 video (pratinjau)</option><option value="3">3 video (paket harian)</option></select></label>
      <label class="field wide" id="modelField">Model<select id="model"></select></label>
    </div>
    <label class="field req">Prompt / naskah (opsional)<textarea id="request" rows="4" maxlength="8000" placeholder="Kosong = agent memilih berita sesuai niche channel. Isi ide, topik, poin-poin, atau naskah narasi lengkap."></textarea><span class="xs">Fakta tetap dicek ke sumber; klaim yang tidak terverifikasi diperbaiki atau dibuang.</span></label>
    <button class="primary" id="go" style="width:100%">Buat video</button>
    <div class="note"><span data-i="info"></span><span>Hasil disimpan di folder channel ini. Tidak ada yang diunggah sampai kamu menekan tombol upload.</span></div>
  </section>
  <section class="card" id="sched"></section>
</div>
<div class="sec-title"><h2>Produksi</h2><span class="muted xs" id="batchCount"></span></div>
<div id="batches"></div>
<div class="sec-title"><h2>Riwayat upload</h2></div>
<section class="card" id="uploads"></section>
</main>
<div id="toast" role="status" aria-live="polite"></div>
<dialog id="addDlg">
<form id="addForm" method="dialog">
  <div class="dlg-head"><h3 id="addTitle">Tambah channel</h3><p id="addHint"></p></div>
  <div class="form">
    <fieldset><legend>Identitas</legend>
      <div class="two">
        <label class="field">Nama profile<input name="name" required pattern="[a-z0-9][a-z0-9\-]{0,39}" placeholder="sejarah" autocomplete="off"><span class="xs">huruf kecil, angka, tanda -</span></label>
        <label class="field">Label channel<input name="label" placeholder="@channel_sejarah"></label>
      </div>
    </fieldset>
    <fieldset><legend>Niche</legend>
      <label class="field">Topik (bahasa Inggris, masuk ke prompt agent)<input name="topic" required placeholder="surprising, verified world history facts"></label>
      <label class="field">Brief tambahan (opsional)<textarea name="brief" rows="2" placeholder="Explain one historical event per video with dates and places."></textarea></label>
      <div class="two">
        <label class="field">Bahasa video<input name="language" value="Indonesian"></label>
        <label class="field">ElevenLabs voice ID<input name="elevenlabs_voice_id" placeholder="kosong = voice default di Pengaturan"></label>
      </div>
    </fieldset>
    <fieldset><legend>YouTube</legend>
      <div class="two">
        <label class="field">Kategori<select name="category_id" id="catSel"></select></label>
        <label class="field">Kode bahasa<input name="language_code" value="id"></label>
      </div>
    </fieldset>
    <fieldset><legend>Jadwal (WIB)</legend>
      <label class="field">3 jam tayang<div class="three"><input type="time" name="slot0" value="12:00" required><input type="time" name="slot1" value="16:00" required><input type="time" name="slot2" value="19:00" required></div></label>
      <label class="field">Jam produksi otomatis<input type="time" name="time" value="08:00" required><span class="xs">Mode otomatis tetap mati sampai kamu nyalakan.</span></label>
    </fieldset>
  </div>
  <div class="dlg-foot"><button type="button" id="addCancel">Batal</button><button class="primary" type="submit">Simpan channel</button></div>
</form>
</dialog>
<dialog id="setDlg">
<form id="setForm" method="dialog">
  <div class="dlg-head"><h3>Pengaturan</h3><p>Tersimpan di database app (<code>credentials/studio.db</code>) dan langsung dipakai. Kolom yang kosong memakai nilai dari <code>.env</code>.</p></div>
  <div class="form" id="setBody"></div>
  <div class="dlg-foot"><button type="button" id="setCancel">Batal</button><button class="primary" type="submit">Simpan</button></div>
</form>
</dialog>
<script>
const ICONS={
  film:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="16" rx="3"/><path d="M10 9.5v5l4.5-2.5z" fill="currentColor"/></svg>',
  plus:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>',
  play:'<svg viewBox="0 0 24 24" fill="currentColor"><path d="M7 4.5v15l13-7.5z"/></svg>',
  spark:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9z"/><path d="M19 16l.8 2.2L22 19l-2.2.8L19 22l-.8-2.2L16 19l2.2-.8z"/></svg>',
  clock:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>',
  info:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/></svg>',
  check:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>',
  x:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg>',
  copy:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/></svg>',
  ext:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/></svg>',
  yt:'<svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5.5v13l11-6.5z"/></svg>',
  gear:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/></svg>',
  ig:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><rect x="4" y="4" width="16" height="16" rx="5"/><circle cx="12" cy="12" r="3.6"/><circle cx="17" cy="7" r=".6" fill="currentColor"/></svg>',
  tt:'<svg viewBox="0 0 24 24" fill="currentColor"><path d="M14 3h3a4.5 4.5 0 0 0 4 4v3a7.4 7.4 0 0 1-4-1.3V15a6 6 0 1 1-6-6v3.2a2.9 2.9 0 1 0 3 2.8z"/></svg>',
};
const STAGES=['naskah','narasi','treatment','scene','render','manifest','final'];
const STATUS={running:['berjalan','warn'],done:['selesai','ok'],failed:['gagal','bad'],stopped:['terhenti','bad']};
const $=s=>document.querySelector(s);
function el(tag,attrs={},...kids){const e=document.createElement(tag);for(const[k,v]of Object.entries(attrs)){if(k==='class')e.className=v;else if(k.startsWith('on'))e.addEventListener(k.slice(2),v);else if(v!==null&&v!==undefined&&v!==false)e.setAttribute(k,v===true?'':v)}for(const k of kids.flat()){if(k===null||k===undefined||k===false||k==='')continue;e.append(k.nodeType?k:document.createTextNode(String(k)))}return e}
// Icons are fixed markup from ICONS above, never user data.
function ic(name){const t=document.createElement('template');t.innerHTML=ICONS[name];return t.content.firstChild}
document.querySelectorAll('[data-i]').forEach(n=>n.prepend(ic(n.dataset.i)));
const put=(node,...kids)=>node.replaceChildren(...kids.flat().filter(k=>k!==null&&k!==undefined&&k!==false&&k!==''));
const pill=(text,cls='',icon)=>el('span',{class:'pill '+cls},icon?ic(icon):null,text);
const platIco=k=>el('span',{class:'plat-ico'},ic(k));
function toast(msg){const t=$('#toast');t.textContent=msg;t.classList.add('show');clearTimeout(toast.t);toast.t=setTimeout(()=>t.classList.remove('show'),5000)}
let profile=(()=>{try{return localStorage.getItem('profile')||''}catch(e){return ''}})();
const current=()=>state.profiles.find(p=>p.name===state.profile)||{label:state.profile};
async function post(url,body){const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json','X-Requested-With':'ui'},body:JSON.stringify({profile:state.profile,...body})});const j=await r.json().catch(()=>({ok:false,error:'HTTP '+r.status}));if(!j.ok)throw new Error(j.error||'Gagal');return j}
const media=p=>'/media?path='+encodeURIComponent(p);
const fmtTime=s=>s?new Date(s).toLocaleString('id-ID',{timeZone:'Asia/Jakarta',dateStyle:'medium',timeStyle:'short'}):'';
let state=null, openVideos=new Set(), openCaps=new Set(), igCaps=new Map(), openSkillLogs=new Set();
const fmtDate=sec=>new Date(sec*1000).toLocaleDateString('id-ID',{timeZone:'Asia/Jakarta',dateStyle:'medium'});
const hhmm=s=>String(s.hour).padStart(2,'0')+'.'+String(s.minute).padStart(2,'0');

function authInfo(a,who){
  if(a&&a.status==='running')return el('div',{class:'auth-box wait'},
    el('div',{},el('span',{class:'dot pulse'}),' Menunggu login '+who+' (maks 5 menit).'),
    a.url?el('a',{class:'btn primary sm',href:a.url,target:'_blank',rel:'noopener'},'Buka halaman login ',ic('ext')):el('span',{class:'xs'},'Menyiapkan link login…'));
  if(a&&a.status==='failed')return el('div',{class:'auth-box fail'},el('b',{},'Login '+who+' gagal'),a.log?el('pre',{},a.log):null);
  return null;
}
function renderEmpty(){
  put($('#channel'),el('div',{class:'blank'},el('div',{class:'logo',style:'margin:0 auto;width:46px;height:46px;border-radius:13px'},ic('film')),
    el('h2',{},'Belum ada channel'),el('p',{class:'muted'},'Tambahkan channel pertama untuk mulai memproduksi video.'),
    el('button',{class:'primary',onclick:openAdd},ic('plus'),'Tambah channel')));
  $('#controls').hidden=true;put($('#batches'),);put($('#uploads'),);
}
function renderChannel(){
  const p=current(), t=p.tiktok||{}, ig=p.instagram||{}, s=state.scheduler, busy=[p.auth,t.auth,ig.auth].some(a=>a&&a.status==='running');
  const yt=el('div',{class:'plat yt'},
    el('div',{class:'plat-name'},platIco('yt'),'YouTube Shorts'),
    el('div',{class:'status'},p.authorized?pill('Terhubung','ok','check'):pill('Belum login','bad','x'),
      p.channel_id?el('span',{class:'id'},p.channel_id):null),
    el('div',{class:'row'},el('button',{class:'sm'+(p.authorized?'':' primary'),onclick:()=>startAuth(p,'youtube'),disabled:busy},p.authorized?'Login ulang':'Login YouTube')),
    authInfo(p.auth,'YouTube'));
  const ttOff=!!t.running||!!t.worker_error, ttLogin=t.login||{};
  const tt=el('div',{class:'plat tt'},
    el('div',{class:'plat-name'},platIco('tt'),'TikTok',el('span',{class:'pill',style:'margin-left:auto'},'browser')),
    el('div',{class:'status'},t.linked?pill('@'+t.username,'ok','check'):pill('Belum terhubung','','x'),
      t.linked&&!t.session&&!t.worker_error?pill('perlu login ulang','bad'):null,
      t.running?el('span',{class:'pill warn'},el('span',{class:'dot pulse'}),t.running==='login'?'browser login terbuka':'browser terbuka'):null),
    t.worker_error?el('div',{class:'ig-note warn'},t.worker_error):null,
    t.pending&&!t.running?el('div',{class:'ig-pick'},el('div',{class:'ig-note'},'Browser login sebagai @'+t.pending+'. Pastikan ini akun TikTok channel '+p.label+'.'),
      el('button',{class:'sm primary',onclick:()=>ttConfirm(p,t.pending),disabled:!!t.worker_error},'Hubungkan @'+t.pending)):null,
    ttLogin.status==='failed'&&!t.running?el('div',{class:'ig-note bad'},ttLogin.message):
      ttLogin.status==='running'&&t.running==='login'?el('div',{class:'ig-note'},ttLogin.message):null,
    t.running&&t.screen?el('a',{class:'sm',href:t.screen,target:'_blank',rel:'noopener'},'Buka layar browser'):null,
    el('div',{class:'row'},el('button',{class:'sm',onclick:()=>startAuth(p,'tiktok'),disabled:busy||ttOff},t.linked?'Login ulang':'Login TikTok'),
      t.linked||t.session?el('button',{class:'sm ghost danger',onclick:()=>ttDisconnect(p),disabled:ttOff},'Putuskan'):null),
    t.linked?el('label',{class:'xs muted',style:'display:flex;gap:6px;align-items:center'},
      el('input',{type:'checkbox',checked:!!t.auto_post,onchange:e=>ttAuto(p,e.target)}),
      'Post otomatis ke TikTok setelah upload YouTube (ikut jadwal YouTube)'):null);
  const cands=ig.candidates||[], igKnown=ig.linked||cands.length||ig.username;
  const igCard=el('div',{class:'plat ig'},
    el('div',{class:'plat-name'},platIco('ig'),'Instagram',el('span',{class:'pill',style:'margin-left:auto'},'Reels')),
    el('div',{class:'status'},ig.linked?pill('@'+ig.username,'ok','check'):cands.length?pill('Pilih akun','warn'):pill('Belum terhubung','','x'),
      ig.linked&&ig.expired?pill('kedaluwarsa','bad'):null),
    ig.linked&&ig.expired?el('div',{class:'ig-note bad'},'Token kedaluwarsa; publikasi ditolak sampai kamu login ulang.'):
      ig.linked&&ig.expires_at?el('div',{class:'ig-note'+(ig.expires_soon?' warn':'')},'Token berlaku sampai '+fmtDate(ig.expires_at)+
        (ig.expires_soon?'. Habis kurang dari 7 hari lagi; login ulang supaya publikasi tidak terhenti.':'')):null,
    !ig.linked&&cands.length?el('div',{class:'ig-pick'},el('div',{class:'ig-note'},'Login menemukan beberapa akun Instagram. Pilih akun untuk channel ini:'),
      cands.map(c=>el('button',{class:'sm',onclick:()=>igSelect(p,c),disabled:busy},'@'+c.username+(c.page?' · '+c.page:'')))):null,
    el('div',{class:'row'},el('button',{class:'sm',onclick:()=>startAuth(p,'instagram'),disabled:busy||!state.instagram_app},igKnown?'Login ulang':'Login Instagram'),
      igKnown?el('button',{class:'sm ghost danger',onclick:()=>igDisconnect(p),disabled:busy},'Putuskan'):null),
    state.instagram_app?null:el('div',{class:'xs muted'},'Isi Meta app ID dan secret di ',el('a',{href:'#',onclick:e=>{e.preventDefault();openSettings()}},'Pengaturan'),' untuk mengaktifkan.'),
    authInfo(ig.auth,'Instagram'));
  put($('#channel'),el('div',{class:'hero'},
    el('div',{class:'who'},el('div',{class:'avatar'},(p.label||'?').replace(/^@/,'').charAt(0).toUpperCase()),
      el('div',{style:'min-width:0'},el('div',{class:'eyebrow'},'Channel aktif'),el('h2',{},p.label),
        el('div',{class:'niche'},p.topic+' · '+p.language),
        el('div',{class:'row'},s.auto?pill('Otomatis · '+hhmm(s)+' WIB','ok','clock'):pill('Manual','',null),
          el('button',{class:'ghost sm',onclick:()=>openEdit(p)},'Edit profil channel'),
          !p.authorized&&!t.linked&&!igKnown&&!busy?el('button',{class:'ghost sm danger',onclick:()=>delProfile(p)},'Hapus profile'):null))),
    el('div',{class:'platforms'},yt,tt,igCard)));
}
async function igSelect(p,c){
  if(!confirm('Hubungkan @'+c.username+(c.page?' (Page '+c.page+')':'')+' ke '+p.label+'?\n\nReel channel ini akan dipublikasikan ke akun itu.'))return;
  try{await post('/api/instagram/select',{account_id:c.account_id});toast('Instagram @'+c.username+' terhubung');refresh()}catch(e){toast(e.message)}
}
async function igDisconnect(p){
  const u=(p.instagram||{}).username;
  if(!confirm('Putuskan Instagram'+(u?' @'+u:'')+' dari '+p.label+'?\n\nToken dihapus dari komputer ini; publikasi berikutnya butuh login ulang. Reel yang sudah tayang tidak terpengaruh.'))return;
  try{await post('/api/instagram/disconnect',{});toast('Instagram diputuskan');refresh()}catch(e){toast(e.message)}
}
async function ttConfirm(p,u){
  if(!confirm('Hubungkan TikTok @'+u+' ke '+p.label+'?\n\nVideo channel ini hanya disiapkan di akun ini; jika browser login ke akun lain, penyiapan dihentikan.'))return;
  try{await post('/api/tiktok/confirm',{username:u});toast('TikTok @'+u+' terhubung');refresh()}catch(e){toast(e.message)}
}
async function ttAuto(p,box){
  const on=box.checked;
  if(on&&!confirm('Post otomatis ke TikTok @'+(p.tiktok||{}).username+'?\n\nSetiap video yang diupload ke YouTube (terjadwal, public, atau oleh scheduler) juga diposting PUBLIC ke TikTok pada jam tayang YouTube, tanpa diperiksa dulu. Worker TikTok harus berjalan (otomatis di container app) dan browser akan terbuka sendiri saat posting.')){box.checked=false;return}
  try{await post('/api/tiktok/auto',{enabled:on});toast(on?'Post otomatis TikTok aktif':'Post otomatis TikTok mati');refresh()}catch(e){box.checked=!on;toast(e.message)}
}
async function ttDisconnect(p){
  const u=(p.tiktok||{}).username;
  if(!confirm('Putuskan TikTok'+(u?' @'+u:'')+' dari '+p.label+'?\n\nSesi browser channel ini dihapus; penyiapan berikutnya butuh login ulang. Video yang sudah terbit tidak terpengaruh.'))return;
  try{await post('/api/tiktok/disconnect',{});toast('TikTok diputuskan');refresh()}catch(e){toast(e.message)}
}
async function startAuth(p,platform){
  const msg=platform==='instagram'?'Mulai login Instagram untuk '+p.label+'?\n\nTombol "Buka halaman login" akan muncul di kartu Instagram. Login dengan akun Facebook yang mengelola Page tertaut ke akun Instagram Professional channel ini, lalu izinkan semua akses yang diminta. Jika ada beberapa akun Instagram, pilih salah satu di kartu setelah login.':
    platform==='tiktok'?'Buka browser login TikTok untuk '+p.label+'?\n\nBrowser terbuka; lihat dan pakai lewat tombol Buka layar browser di kartu TikTok. Login ke akun TikTok channel ini dan selesaikan verifikasi sendiri. Setelah akun terbaca, browser tertutup dan kartu TikTok meminta konfirmasi akunnya.':
    'Mulai login Google untuk '+p.label+'?\n\nTombol "Buka halaman login" akan muncul di kartu YouTube. Pilih akun dan channel yang benar. Jika channel ID sudah tercatat, token hanya disimpan bila channelnya cocok.';
  if(!confirm(msg))return;
  try{await post('/api/auth',{platform});toast(platform==='tiktok'?'Browser login TikTok dibuka; klik Buka layar browser':'Klik "Buka halaman login" di kartu channel');refresh()}catch(e){toast(e.message)}
}
async function delProfile(p){
  if(!confirm('Hapus profile '+p.label+'? (Hanya file profile; belum ada token atau video.)'))return;
  try{await post('/api/profile/delete',{});profile='';try{localStorage.removeItem('profile')}catch(_){}state=null;refresh()}catch(e){toast(e.message)}
}
function sw(on,onclick,disabled,label){return el('button',{class:'switch',role:'switch','aria-checked':String(!!on),'aria-label':label,onclick,disabled})}
function renderScheduler(s){
  const on=s.state==='running', p=current();
  const last=s.last&&s.last.date?`${s.last.date} · ${s.last.status}${s.last.exit_code!==undefined?' (exit '+s.last.exit_code+')':''}`:'belum pernah';
  put($('#sched'),
    el('div',{class:'card-head'},el('h3',{},ic('clock'),'Jadwal otomatis'),
      s.current?pill('Sedang produksi: '+s.current,'warn'):on?pill('Aktif','ok'):pill('Mati','')),
    el('div',{class:'switch-row'},el('div',{},el('div',{class:'t'},'Scheduler harian'),el('div',{class:'d'},'Untuk semua channel otomatis; tetap aktif setelah app restart.')),
      sw(on,()=>schedAct(on?'stop':'start'),false,'Scheduler harian')),
    el('div',{class:'switch-row'},el('div',{},el('div',{class:'t'},p.label+' ikut otomatis'),
        el('div',{class:'d'},s.auto?`Produksi 3 video tiap hari ${hhmm(s)} WIB, lalu upload terjadwal.`:p.authorized?'Manual: video hanya dibuat saat kamu klik Buat video.':'Login YouTube dulu untuk mengaktifkan.')),
      sw(s.auto,()=>setAuto(!s.auto),!s.auto&&!p.authorized,'Channel otomatis')),
    el('dl',{class:'facts'},el('dt',{},'Urutan'),el('dd',{},s.order),
      el('dt',{},'Channel otomatis'),el('dd',{},s.auto_profiles.join(', ')||'tidak ada'),
      el('dt',{},'Terakhir'),el('dd',{},last)),
    s.here?null:el('div',{class:'alert bad'},'Scheduler sudah berjalan di instance app lain pada folder ini; instance ini tidak menjalankannya.'),
    on&&!s.auto_profiles.length?el('div',{class:'alert warn'},'Scheduler aktif, tapi belum ada channel otomatis.'):null);
}
async function setAuto(on){
  const s=state.scheduler, p=current();
  if(on){
    let msg='Jadikan '+p.label+' otomatis? Setiap hari pukul '+hhmm(s)+' WIB scheduler membuat 3 video dan menjadwalkan upload public ke channel ini.';
    if(s.due_now&&s.state==='running')msg+='\n\nPERHATIAN: scheduler aktif dan sudah lewat '+hhmm(s)+', jadi produksi + upload untuk channel ini langsung dimulai.';
    if(!confirm(msg))return;
  }
  try{await post('/api/auto',{on});toast(p.label+(on?' otomatis':' manual'));refresh()}catch(e){toast(e.message)}
}
async function schedAct(action){
  const s=state.scheduler;
  if(action==='start'){
    if(!s.auto_profiles.length&&!confirm('Belum ada channel otomatis; scheduler tidak akan membuat apa pun. Tetap nyalakan?'))return;
    let msg='Nyalakan scheduler? Setiap hari ia membuat 3 video mengikuti urutan provider '+s.order+' dan menjadwalkan upload public untuk channel: '+(s.auto_profiles.join(', ')||'-')+'.';
    if(s.runs_immediately.length)msg+='\n\nPERHATIAN: hari ini belum jalan dan jamnya sudah lewat untuk '+s.runs_immediately.join(', ')+', jadi produksi + upload langsung dimulai dalam 1 menit.';
    if(!confirm(msg))return;
  }else if(s.current&&!confirm('Matikan scheduler? Produksi '+s.current+' yang sedang berjalan tetap diselesaikan.'))return;
  try{await post('/api/scheduler',{action});toast(action==='start'?'Scheduler dinyalakan':'Scheduler dimatikan');refresh()}catch(e){toast(e.message)}
}

function pipe(stages){
  const done=new Set(stages), n=STAGES.filter(x=>done.has(x)).length, lastStage=STAGES.filter(x=>done.has(x)).pop();
  return [el('div',{class:'pipe',title:STAGES.join(' → ')},STAGES.map(x=>el('i',{class:done.has(x)?'on':'',title:x}))),
    el('div',{class:'pipe-label'},n?`Tahap ${n}/${STAGES.length}: ${lastStage}`:'Belum ada tahap')];
}
function renderStory(s,batch){
  if(!s.title)return el('div',{class:'story compact'},el('b',{class:'small'},s.path.split('/').pop()),...pipe(s.stages));
  const key=s.video, playing=s.video&&openVideos.has(key), p=current(), t=p.tiktok||{}, ig=p.instagram||{};
  const toggle=()=>{openVideos.has(key)?openVideos.delete(key):openVideos.add(key);render()};
  const thumb=!s.video?el('div',{class:'thumb none'},'video tidak ada di sini'):
    playing?el('video',{src:media(s.video),controls:true,autoplay:true,preload:'metadata',poster:s.poster?media(s.poster):null}):
    el('button',{class:'thumb',onclick:toggle,'aria-label':'Putar video'},s.poster?el('img',{src:media(s.poster),alt:''}):null,el('span',{class:'play'},ic('play')));
  const up=s.uploads['upload-state.json'], priv=s.uploads['private-test-state.json'], tt=s.uploads['tiktok-upload-state.json'];
  const pills=[s.valid==='ok'?pill('Validasi lolos','ok','check'):pill(s.valid,'bad','x')];
  if(s.duration)pills.push(pill(s.duration+' dtk'));
  if(up)pills.push(up.video_id?el('a',{class:'pill info',href:'https://youtu.be/'+up.video_id,target:'_blank',rel:'noopener'},ic('yt'),'YouTube · '+up.status):pill('YouTube: status tidak pasti, cek Studio','warn'));
  if(priv)pills.push(priv.video_id?el('a',{class:'pill',href:'https://youtu.be/'+priv.video_id,target:'_blank',rel:'noopener'},'private test'):pill('private test'));
  if(tt)pills.push(pill('TikTok · '+({sent_to_inbox:'draft di inbox',processing:'diproses',failed:'gagal',upload_started:'status tidak pasti'}[tt.status]||tt.status),
    tt.status==='sent_to_inbox'?'ok':tt.status==='failed'?'bad':'warn'));
  const igs=s.uploads['instagram-upload-state.json'], igt=s.uploads['instagram-test-state.json'];
  const igv=igView(igs,s.uploading_mode);
  if(igv)pills.push(igs.status==='published'&&/^https:\/\//.test(igs.permalink||'')?el('a',{class:'pill ok',href:igs.permalink,target:'_blank',rel:'noopener'},platIco('ig'),'Instagram · tayang ',ic('ext')):
    pill('Instagram · '+igv[0],igv[1]));
  if(igt)pills.push(igt.status==='ready'?pill('Uji OK (belum tayang)','ok','check'):igt.status==='failed'?pill('Uji Instagram gagal','bad'):
    pill(s.uploading_mode==='instagram-test'?'Uji Instagram berjalan':'Uji Instagram terhenti','warn'));
  const tb=s.uploads['tiktok-browser-state.json'], tbOpen=t.running==='prepare'&&t.manifest===s.manifest, tbv=tb?TT_STATES[tb.status]||[tb.status,'warn']:null;
  if(tbv)pills.push(pill('TikTok · '+(tbOpen&&!['ready','uploading','preparing','posting'].includes(tb.status)?'browser masih terbuka':
    tb.status==='queued'&&tb.post_at?tbv[0]+' '+fmtTime(new Date(tb.post_at*1000).toISOString()):tbv[0]),tbv[1]));
  if(s.uploading)pills.push(el('span',{class:'pill warn'},el('span',{class:'dot pulse'}),'mengunggah…'));
  const ready=!batch.archived&&s.video&&s.valid==='ok'&&!s.uploading;
  const canIg=ready&&ig.linked&&!ig.expired&&(!igs||igs.status==='failed');
  // Lost publish response: only the container status at Meta can tell whether the Reel is live.
  const canCheck=!batch.archived&&!s.uploading&&ig.linked&&!ig.expired&&igs&&igs.status==='publishing'&&!igs.media_id&&!!igs.container_id;
  const igErr=igs&&igs.error&&(igv[1]!=='ok')?el('div',{class:'ig-err'},'Instagram: '+igs.error):
    igt&&igt.status==='failed'&&igt.error?el('div',{class:'ig-err'},'Uji Instagram: '+igt.error):null;
  const igBtns=[canIg?el('button',{class:'sm',onclick:()=>doUpload(s,'instagram-test')},'Uji Instagram'):null,
    canIg?el('button',{class:'sm primary',onclick:()=>doUpload(s,'instagram')},'Publikasikan Reel'):null,
    canCheck?el('button',{class:'sm',onclick:()=>igCheck(s)},'Periksa status'):null,
    igv&&igv[2]&&!s.uploading?el('button',{class:'sm ghost danger',onclick:()=>igClear(s,igs)},'Hapus status (sudah dicek)'):null].filter(Boolean);
  const canYt=ready&&p.authorized&&!up;
  const ytBtns=[canYt&&!priv?el('button',{class:'sm',onclick:()=>doUpload(s,'private')},'Private'):null,
    canYt?el('button',{class:'sm',onclick:()=>doUpload(s,'schedule')},'Jadwalkan'):null,
    canYt?el('button',{class:'sm primary',onclick:()=>doUpload(s,'public')},'Public sekarang'):null].filter(Boolean);
  const canTt=ready&&!tt&&t.linked&&!t.running&&!t.worker_error&&(!tb||TT_RETRY.includes(tb.status));
  const ttChecked=tb&&!tbOpen&&['uploading','ready','closed','uncertain','posting'].includes(tb.status)&&!t.worker_error;
  const ttBtns=[canTt?el('button',{class:'sm',onclick:()=>doUpload(s,'tiktok')},tb&&tb.status!=='queued'?'Siapkan ulang':'Siapkan di TikTok'):null,
    canTt?el('button',{class:'sm primary',onclick:()=>doUpload(s,'tiktok-post')},'Post sekarang'):null,
    ttChecked?el('button',{class:'sm',onclick:()=>ttVideo(s,'published')},'Sudah terbit'):null,
    ttChecked?el('button',{class:'sm ghost danger',onclick:()=>ttVideo(s,'clear-state')},'Hapus status (sudah dicek)'):null,
    tb&&tb.status==='queued'&&!tbOpen?el('button',{class:'sm ghost danger',onclick:()=>ttVideo(s,'cancel')},'Batalkan post otomatis'):null].filter(Boolean);
  const ttNote=tb&&tb.message&&!['published_by_user','published'].includes(tb.status)?el('div',{class:tbv[1]==='bad'?'ig-err':'xs muted'},'TikTok: '+tb.message):null;
  const actions=el('div',{class:'actions'},
    ytBtns.length?el('div',{class:'act'},el('span',{class:'act-label'},platIco('yt'),'YouTube'),ytBtns):null,
    ttBtns.length?el('div',{class:'act'},el('span',{class:'act-label'},platIco('tt'),'TikTok'),ttBtns):null,
    igBtns.length?el('div',{class:'act'},el('span',{class:'act-label'},platIco('ig'),'Instagram'),igBtns):null,
    playing?el('button',{class:'sm ghost',onclick:toggle},'Tutup video'):null);
  return el('div',{class:'story'+(playing?' playing':'')},thumb,el('div',{style:'min-width:0'},
    el('h3',{},s.title),
    s.publish_at?el('div',{class:'meta'},'Jadwal tayang: '+fmtTime(s.publish_at)):null,
    el('div',{class:'pills'},pills),
    igErr,ttNote,
    ...pipe(s.stages),
    actions.childNodes.length?actions:null,
    el('div',{class:'more'},
      canIg&&s.ig_caption?igCaption(s):null,
      s.caption&&t.linked?el('details',{class:'caption'},el('summary',{},'Caption TikTok'),el('pre',{},s.caption),
        el('button',{class:'sm',style:'margin-top:8px',onclick:()=>navigator.clipboard.writeText(s.caption).then(()=>toast('Caption disalin'),()=>toast('Gagal menyalin'))},ic('copy'),'Salin caption')):null,
      s.sources.length?el('details',{},el('summary',{},s.sources.length+' sumber'),el('ul',{class:'sources small'},s.sources.map(u=>el('li',{},el('a',{href:u,target:'_blank',rel:'noopener'},u))))):null)));
}
// [label, pill class] per tiktok_browser status; TT_RETRY mirrors tiktok_browser.RETRYABLE.
const TT_STATES={preparing:['menyiapkan','warn'],uploading:['mengunggah di browser','warn'],ready:['siap, periksa browser lalu Post','warn'],
  closed:['browser ditutup, cek TikTok','warn'],uncertain:['tidak pasti, cek TikTok','warn'],published_by_user:['ditandai terbit','ok'],
  queued:['post otomatis','warn'],posting:['memposting otomatis','warn'],published:['terbit otomatis','ok'],
  failed:['gagal','bad'],needs_login:['perlu login ulang','bad'],captcha:['perlu verifikasi','bad'],unreadable:['status tidak terbaca','bad']};
const TT_RETRY=['queued','preparing','failed','needs_login','captcha'];
async function ttVideo(s,action){
  const u=(current().tiktok||{}).username||'';
  const ask=action==='published'?'Tandai "'+s.title+'" sudah terbit di TikTok @'+u+'?\n\nPastikan dulu videonya memang ada di profil TikTok. Setelah ditandai, video ini tidak bisa disiapkan lagi.':
    'Hapus status TikTok untuk "'+s.title+'"?\n\nPeriksa dulu profil TikTok @'+u+': jika video ini sudah terbit di sana, JANGAN hapus; pilih Sudah terbit. Setelah dihapus, video bisa disiapkan lagi dan bisa terbit dua kali. File status lama disimpan sebagai cadangan.';
  if(action==='cancel'){if(!confirm('Batalkan post otomatis TikTok untuk "'+s.title+'"?'))return;action='clear-state'}
  else if(!confirm(ask))return;
  try{await post('/api/tiktok/'+action,{manifest:s.manifest});toast(action==='published'?'Ditandai terbit':'Status TikTok dihapus (cadangan disimpan)');refresh()}catch(e){toast(e.message)}
}
function igView(st,mode){
  // [label, pill class, needs a manual check]
  if(!st)return null;
  if(st.status==='published')return ['tayang','ok'];
  if(st.status==='failed')return ['gagal','bad'];
  if(mode==='instagram-check')return ['memeriksa status','warn'];
  const running=mode==='instagram';
  const busy={started:'dimulai',uploading:'mengunggah',processing:'diproses',publishing:'mempublikasikan'}[st.status];
  if(running&&busy)return [busy,'warn'];
  return ['Perlu diperiksa','warn',true];
}
function igCaption(s){
  const key=s.manifest, text=igCaps.has(key)?igCaps.get(key):s.ig_caption;
  const count=el('span',{class:'xs muted'},[...text].length+'/2200');
  const box=el('textarea',{class:'igcap','aria-label':'Caption Instagram',spellcheck:'false',
    oninput:e=>{igCaps.set(key,e.target.value);count.textContent=[...e.target.value].length+'/2200'}});
  box.value=text;
  return el('details',{class:'caption igbox',open:openCaps.has(key)||null,ontoggle:e=>{e.target.open?openCaps.add(key):openCaps.delete(key)}},
    el('summary',{},'Caption Instagram'+(igCaps.has(key)&&igCaps.get(key)!==s.ig_caption?' (diubah)':'')),box,
    el('div',{class:'row',style:'margin-top:6px'},count,
      el('button',{class:'sm ghost',onclick:()=>{igCaps.delete(key);render()}},'Kembalikan bawaan')));
}
async function igClear(s,st){
  const u=(st&&st.username)||(current().instagram||{}).username||'';
  if(!confirm('Hapus status Instagram untuk "'+s.title+'"?\n\nPeriksa dulu akun Instagram'+(u?' @'+u:'')+': jika Reel ini sudah tayang di sana, JANGAN hapus. Coba Periksa status dulu jika tombolnya ada. Setelah status dihapus, tombol Publikasikan Reel muncul lagi dan video bisa tayang dua kali. File status lama disimpan sebagai cadangan.'))return;
  try{await post('/api/instagram/clear-state',{manifest:s.manifest});toast('Status Instagram dihapus (cadangan disimpan)');refresh()}catch(e){toast(e.message)}
}
async function igCheck(s){
  if(!confirm('Periksa status Reel "'+s.title+'" di Instagram?\n\nHanya membaca status container di Meta; tidak mempublikasikan ulang. Jika Reel sudah terbit, status menjadi tayang. Jika masih tidak pasti, periksa akun Instagram sendiri.'))return;
  try{await post('/api/upload',{manifest:s.manifest,mode:'instagram-check'});toast('Pemeriksaan status dimulai');refresh()}catch(e){toast(e.message)}
}
async function doUpload(s,mode){
  if(mode==='instagram'||mode==='instagram-test'){
    const caption=igCaps.has(s.manifest)?igCaps.get(s.manifest):s.ig_caption, u=(current().instagram||{}).username;
    if(!caption.trim())return toast('Caption Instagram kosong');
    if([...caption].length>2200)return toast('Caption lebih dari 2200 karakter');
    const ask=mode==='instagram'?'Publikasikan "'+s.title+'" sebagai Reel ke @'+u+'? Ini langsung tayang publik.':
      'Uji Instagram untuk "'+s.title+'" ke @'+u+'?\n\nVideo diunggah dan diproses Instagram, tetapi TIDAK dipublikasikan. Tidak ada yang tayang.';
    if(!confirm(ask))return;
    try{await post('/api/upload',{manifest:s.manifest,mode,caption});toast(mode==='instagram'?'Publikasi Reel dimulai':'Uji Instagram dimulai');refresh()}catch(e){toast(e.message)}
    return;
  }
  const label={private:'PRIVATE (tidak terlihat publik)',schedule:'TERJADWAL, tayang public '+fmtTime(s.publish_at),public:'PUBLIC SEKARANG, langsung tayang di channel'}[mode];
  const p=current();
  const msg=mode==='tiktok-post'?'Post "'+s.title+'" ke TikTok @'+(p.tiktok||{}).username+' SEKARANG?\n\nVideo langsung diposting PUBLIC (Everyone) tanpa menunggu YouTube dan tanpa diperiksa dulu'+
      ((s.uploads['tiktok-browser-state.json']||{}).status==='queued'?'; post otomatis terjadwalnya diganti dengan ini':'')+'. Browser bisa dilihat lewat Buka layar browser.':
    mode==='tiktok'?'Siapkan "'+s.title+'" di TikTok @'+(p.tiktok||{}).username+'?\n\nBrowser terbuka (lihat lewat Buka layar browser), memilih video dan mengisi caption, lalu BERHENTI sebelum Post. Periksa, klik Post sendiri, lalu tutup browser. Aplikasi tidak bisa memastikan hasilnya; setelah memeriksa profil TikTok, klik Sudah terbit.':
    'Upload "'+s.title+'" ke channel '+p.label+' ('+p.channel_id+') sebagai '+label+'?'+
    (mode!=='private'&&(p.tiktok||{}).auto_post?'\n\nSetelah itu video juga diposting PUBLIC ke TikTok @'+p.tiktok.username+(mode==='public'?' sekarang.':' pada jam tayang yang sama.'):'');
  if(!confirm(msg))return;
  try{await post('/api/upload',{manifest:s.manifest,mode});toast(mode==='tiktok-post'?'Posting ke TikTok dimulai':mode==='tiktok'?'Browser TikTok dibuka; klik Buka layar browser':'Upload dimulai');refresh()}catch(e){toast(e.message)}
}
const MODES={private:'private',schedule:'terjadwal',public:'public',tiktok:'TikTok (browser)','tiktok-post':'Post TikTok',instagram:'Instagram Reel','instagram-test':'Uji Instagram','instagram-check':'Periksa Instagram'};
function render(){
  if(!state)return;
  $('#clock').textContent=fmtTime(state.now)+' WIB';
  const cat=$('#catSel');
  if(!cat.options.length){Object.entries(state.categories).forEach(([id,n])=>cat.append(el('option',{value:id},n+' ('+id+')')));cat.value='28'}
  $('#editProfile').disabled=!state.profile;
  if(!state.profile){put($('#profile'),el('option',{},'—'));return renderEmpty()}
  $('#controls').hidden=false;
  const sel=$('#profile');
  const opts=state.profiles.map(p=>p.name+p.label+p.auto).join();
  if(sel.dataset.k!==opts){sel.dataset.k=opts;sel.replaceChildren(...state.profiles.map(p=>el('option',{value:p.name},p.label+(p.auto?' · otomatis':''))))}
  sel.value=state.profile;
  renderChannel();
  const agentSel=$('#agent'),provs=state.providers||[];
  const ak=state.agents.join()+'|'+provs.map(p=>p.name+p.label+p.type+p.models.join('/')).join();
  if(agentSel.dataset.k!==ak){
    const prev=agentSel.value;agentSel.dataset.k=ak;
    put(agentSel,el('option',{value:'auto'},'Otomatis (ikut urutan)'),state.agents.map(a=>el('option',{value:a},a)),provs.length?el('optgroup',{label:'Provider custom'},
      provs.map(p=>el('option',{value:'provider:'+p.name},p.label+' · '+(p.type==='openai'?'OpenAI':'Claude API')))):null);
    if([...agentSel.options].some(o=>o.value===prev))agentSel.value=prev;
    Object.keys(models).filter(k=>k.startsWith('provider:')).forEach(k=>delete models[k]);
    $('#model').dataset.for='';loadModels();
  }
  const running=state.batches.some(b=>b.status==='running'&&!b.archived);
  $('#go').disabled=running;put($('#go'),running?'Produksi sedang berjalan…':'Buat video');
  acctHint();
  renderScheduler(state.scheduler);
  const live=state.batches.filter(b=>!b.archived), arch=state.batches.filter(b=>b.archived);
  $('#batchCount').textContent=live.length?live.length+' batch':'';
  const card=b=>{const[label,cls]=STATUS[b.status]||[b.status,''];return el('section',{class:'card batch'},
    el('div',{class:'batch-head'},el('b',{},b.name),
      el('span',{class:'pill '+cls},b.status==='running'?el('span',{class:'dot pulse'}):null,label+(b.exit_code?' (exit '+b.exit_code+')':'')),
      b.agent?pill(b.agent+(b.model?' · '+b.model:'')):null,el('span',{class:'muted xs upd'},'diperbarui '+fmtTime(b.updated))),
    b.request?el('div',{class:'batch-req',title:b.request},'Prompt: '+b.request):null,
    b.log?el('pre',{},b.log):null,
    b.skill_log?el('details',{class:'skill-log',open:openSkillLogs.has(b.path)||null,ontoggle:e=>{e.target.open?openSkillLogs.add(b.path):openSkillLogs.delete(b.path)}},el('summary',{},'Log penggunaan skill'),el('div',{class:'xs muted'},'Laporan agent; bukan verifikasi independen.'),el('pre',{},b.skill_log)):null,
    el('div',{class:'batch-body'},b.stories.length?b.stories.map(s=>renderStory(s,b)):el('div',{class:'empty'},b.status==='running'?'Riset & naskah sedang dikerjakan agent…':'Belum ada cerita')))};
  put($('#batches'),...(live.length?live.map(card):[el('section',{class:'card empty'},'Belum ada produksi. Klik "Buat video" untuk mulai.')]),
    ...(arch.length?[el('details',{class:'archive'},el('summary',{},'Arsip dari checkout utama ('+arch.length+')'),...arch.map(card))]:[]));
  put($('#uploads'),state.uploads.length?el('div',{class:'ulist'},state.uploads.map(u=>{const[label,cls]=STATUS[u.status]||[u.status,''];
    return el('div',{class:'urow'},pill(label,cls),pill(MODES[u.mode]||u.mode,'info'),el('span',{class:'path',title:u.manifest},u.manifest.replace(/^outputs\//,'').replace(/\/manifest\.json$/,'')),
      el('span',{class:'muted xs'},fmtTime(u.started)),
      u.log?(u.status==='done'?el('details',{},el('summary',{},'log'),el('pre',{},u.log)):el('pre',{},u.log)):null)})):
    el('div',{class:'empty'},'Belum ada upload dari app.'));
}
async function refresh(){
  try{const r=await fetch('/api/state?profile='+encodeURIComponent(profile));const j=await r.json();
    if(j.ok===false){if(profile){profile='';return refresh()}$('#clock').textContent=j.error;return}
    state=j;
    // Keep playing videos untouched: only re-render when nothing is playing.
    // Nor while a caption is being edited, so the cursor stays put.
    const typing=document.activeElement&&document.activeElement.classList.contains('igcap');
    if(!typing&&![...document.querySelectorAll('video')].some(v=>!v.paused))render();
  }catch(e){$('#clock').textContent='app tidak terhubung'}
}
let editing=null;
function openForm(p){
  const f=$('#addForm'), x=f.elements;editing=p?p.name:null;f.reset();x.name.readOnly=!!p;
  $('#addTitle').textContent=p?'Ubah channel '+p.label:'Tambah channel';
  $('#addHint').textContent=p?'Berlaku untuk produksi dan upload berikutnya. Login dan mode otomatis tidak berubah.':'Profile disimpan dulu. Login YouTube, TikTok dan Instagram dilakukan dari kartu channel kapan saja.';
  $('#catSel').value='28';
  if(p){const d=p.form;x.name.value=p.name;
    for(const k of ['label','topic','brief','language','elevenlabs_voice_id','category_id','language_code'])x[k].value=d[k]??'';
    d.slots.forEach((s,i)=>x['slot'+i].value=s);x.time.value=String(d.hour).padStart(2,'0')+':'+String(d.minute).padStart(2,'0')}
  $('#addDlg').showModal();
}
const openAdd=()=>openForm(null), openEdit=p=>openForm(p);
$('#add').onclick=openAdd;
$('#editProfile').onclick=()=>{if(state&&state.profile)openEdit(current())};
$('#addCancel').onclick=()=>$('#addDlg').close();
$('#addForm').onsubmit=async e=>{
  e.preventDefault();const f=Object.fromEntries(new FormData(e.target));
  const body={...f,slots:[f.slot0,f.slot1,f.slot2]};
  try{
    if(editing){await post('/api/profile/update',{...body,profile:editing});$('#addDlg').close();toast('Channel diperbarui');return refresh()}
    const r=await post('/api/profile/create',body);$('#addDlg').close();e.target.reset();
    profile=r.profile;try{localStorage.setItem('profile',profile)}catch(_){}state=null;await refresh();
    toast('Channel dibuat. Login YouTube dari kartu channel saat siap.')}catch(err){toast(err.message)}};
const SET_GROUPS=[['Instagram',['INSTAGRAM_APP_ID','INSTAGRAM_APP_SECRET','INSTAGRAM_REDIRECT_PORT','INSTAGRAM_CONFIG_ID']],['ElevenLabs',['ELEVENLABS_API_KEY','ELEVENLABS_VOICE_ID','ELEVENLABS_MODEL_ID']]];
let settings=null, cleared=new Set();
async function openSettings(){
  try{const r=await fetch('/api/settings');settings=await r.json();if(!settings.ok)throw new Error(settings.error||'Gagal')}catch(e){return toast(e.message)}
  cleared=new Set();
  const by=Object.fromEntries(settings.settings.map(s=>[s.key,s]));
  const src=s=>s.source==='app'?pill('tersimpan','ok'):s.source==='env'?pill('dari .env'):pill('kosong','warn');
  const field=s=>{
    // Secrets never come back from the server: an empty box keeps the saved value.
    const input=el('input',{name:s.key,type:s.secret?'password':'text',autocomplete:'off',spellcheck:'false','aria-label':s.label,
        placeholder:s.secret?(s.hint?s.hint+' · isi untuk mengganti':'belum diisi'):(s.fallback?'.env: '+s.fallback:'')});
    if(!s.secret)input.value=s.value||'';
    const clear=s.secret&&s.source==='app'?el('button',{type:'button',class:'sm ghost danger',onclick:e=>{cleared.add(s.key);input.value='';input.placeholder='dihapus saat disimpan';e.currentTarget.remove()}},'Hapus'):null;
    return el('div',{class:'field'},el('span',{class:'row'},s.label,src(s)),el('div',{class:'set-row'},input,clear));
  };
  put($('#setBody'),SET_GROUPS.map(([g,keys])=>el('fieldset',{},el('legend',{},g),keys.map(k=>field(by[k])),
    g==='Instagram'?el('div',{class:'xs muted'},'Redirect URI untuk app Meta (Facebook Login for Business → Valid OAuth Redirect URIs): ',el('code',{},settings.instagram_redirect),
      '. Configuration ID adalah ID konfigurasi Facebook Login for Business; jika diisi, login memakai konfigurasi itu dan menggantikan daftar izin (scope). Port diganti? Samakan juga INSTAGRAM_REDIRECT_PORT di .env agar port Docker ikut.'):null)),
    el('fieldset',{id:'provBox'}),el('fieldset',{id:'acctBox'}),el('fieldset',{id:'orderBox'}));
  orderDraft=null;
  renderProviders();renderOrder();renderAccounts();
  $('#setDlg').showModal();
}
const URL_HINT={openai:'https://api.example.com/v1',anthropic:'https://api.example.com (tanpa /v1)'};
function renderProviders(){
  // Provider buttons save on their own; they never submit the settings form.
  const types=settings.provider_types;
  const inp=(label,attrs)=>el('input',{autocomplete:'off',spellcheck:'false','aria-label':label,...attrs});
  const f={name:inp('Nama provider',{placeholder:'contoh: openrouter'}),label:inp('Label',{placeholder:'nama tampilan (opsional)'}),
    type:el('select',{'aria-label':'Format API'},Object.entries(types).map(([k,v])=>el('option',{value:k},v))),
    base_url:inp('Base URL',{placeholder:URL_HINT.openai}),api_key:inp('API key',{type:'password',autocomplete:'new-password',placeholder:'API key'}),
    models:inp('Model',{placeholder:'model-a, model-b'})};
  f.type.onchange=()=>f.base_url.placeholder=URL_HINT[f.type.value];
  const lbl=(t,i)=>el('label',{class:'field'},t,i);
  const edit=p=>{f.name.value=p.name;f.name.readOnly=true;f.label.value=p.label;f.type.value=p.type;f.type.onchange();f.base_url.value=p.base_url;
    f.api_key.value='';f.api_key.placeholder=(p.key_hint||'tanpa key')+' · isi untuk mengganti';f.models.value=p.models.join(', ');f.name.focus()};
  const reload=async msg=>{const r=await fetch('/api/settings');settings=await r.json();renderProviders();renderOrder();toast(msg);refresh()};
  const save=async()=>{try{await post('/api/provider/save',{name:f.name.value.trim(),label:f.label.value.trim(),type:f.type.value,
    base_url:f.base_url.value.trim(),api_key:f.api_key.value.trim(),models:f.models.value});await reload('Provider disimpan')}catch(e){toast(e.message)}};
  const del=async p=>{if(!confirm('Hapus provider '+p.label+'? API key-nya ikut terhapus.'))return;
    try{await post('/api/provider/delete',{name:p.name});await reload('Provider dihapus')}catch(e){toast(e.message)}};
  put($('#provBox'),el('legend',{},'Provider custom'),
    el('div',{class:'xs muted'},'Format Claude API dijalankan lewat Claude Code, format OpenAI lewat opencode. Pilih provider di kolom Agent saat membuat video, atau masukkan ke Urutan provider.'),
    settings.providers.map(p=>el('div',{class:'prov'},
      el('div',{},el('b',{},p.label),' ',pill(types[p.type]||p.type),el('div',{class:'xs muted'},p.base_url+' · '+p.models.join(', ')+(p.key_hint?' · key '+p.key_hint:' · tanpa key'))),
      el('div',{class:'set-row'},el('button',{type:'button',class:'sm',onclick:()=>edit(p)},'Ubah'),
        el('button',{type:'button',class:'sm ghost danger',onclick:()=>del(p)},'Hapus')))),
    el('div',{class:'prov-form'},el('div',{class:'two'},lbl('Nama',f.name),lbl('Label',f.label)),
      el('div',{class:'two'},lbl('Format API',f.type),lbl('API key',f.api_key)),lbl('Base URL',f.base_url),
      lbl('Model (pisahkan dengan koma; yang pertama jadi default)',f.models),
      el('div',{class:'set-row'},el('button',{type:'button',class:'sm primary',onclick:save},'Simpan provider'),
        el('button',{type:'button',class:'sm ghost',onclick:renderProviders},'Kosongkan'))));
}
let orderDraft=null;  // rows being edited in Urutan provider; null = take the saved order
const orderRow=r=>({kind:r.kind,name:r.name,model:r.model});
const sameRow=(a,b)=>a.kind===b.kind&&a.name===b.name;
function renderOrder(){
  // Order buttons edit a draft; only "Simpan urutan" stores it. Model lists come from the same source as Buat video.
  const o=settings.order,provs=settings.providers,saved=o.rows.map(orderRow);
  orderDraft=(orderDraft||saved).filter(r=>r.kind==='agent'||provs.some(p=>p.name===r.name));
  const dirty=JSON.stringify(orderDraft)!==JSON.stringify(saved);
  const provOf=r=>provs.find(p=>p.name===r.name);
  const status=r=>{const s=o.rows.find(x=>sameRow(x,r));if(!s)return pill('belum disimpan');
    return s.state==='siap'?pill('siap','ok'):s.state==='limit'?pill('limit sampai '+s.until,'warn'):pill('tidak bisa dipakai: '+s.reason,'bad')};
  // Reset limit for rows with one mark of their own: opencode, custom providers, and Codex while it has no saved account (host login).
  const ownMark=r=>r.kind==='provider'||r.name==='opencode'||(r.name==='codex'&&!settings.accounts.codex.length);
  const limited=r=>(o.rows.find(x=>sameRow(x,r))||{}).state==='limit';
  const reloadOrder=async msg=>{const r=await fetch('/api/settings');const j=await r.json();if(!j.ok)throw new Error(j.error||'Gagal');
    settings=j;renderOrder();toast(msg);refresh()};
  const reset=async r=>{try{
    if(r.kind==='agent'&&r.name==='codex')await post('/api/account/clear-limit',{agent:'codex',name:'host'});
    else await post('/api/order/clear-limit',{kind:r.kind,name:r.name});
    await reloadOrder('Limit '+r.name+' direset')}catch(e){toast(e.message)}};
  const move=(i,d)=>{[orderDraft[i],orderDraft[i+d]]=[orderDraft[i+d],orderDraft[i]];renderOrder()};
  const modelSel=r=>{const sel=el('select',{'aria-label':'Model '+r.name});
    const fill=list=>{const opts=r.model&&!list.includes(r.model)?[r.model,...list]:list;
      put(sel,el('option',{value:''},r.kind==='provider'&&list.length?'default ('+list[0]+')':'default'),opts.map(m=>el('option',{value:m},m)));
      sel.value=r.model};
    sel.onchange=()=>{r.model=sel.value;renderOrder()};
    if(r.kind==='provider')fill((provOf(r)||{}).models||[]);
    else if(models[r.name])fill(models[r.name]);
    else{fill([]);fetchModels(r.name).then(list=>{if(sel.isConnected)fill(list)})}
    return sel};
  const choices=[...settings.agents.map(a=>({kind:'agent',name:a,label:a})),
    ...provs.map(p=>({kind:'provider',name:p.name,label:p.label+' · provider custom'}))].filter(c=>!orderDraft.some(r=>sameRow(r,c)));
  const addSel=el('select',{'aria-label':'Provider untuk ditambahkan'},choices.map((c,i)=>el('option',{value:i},c.label)));
  const add=()=>{const c=choices[+addSel.value];orderDraft.push({kind:c.kind,name:c.name,model:''});renderOrder()};
  const save=async()=>{try{const j=await post('/api/order/save',{rows:orderDraft});settings.order=j.order;orderDraft=null;
    renderOrder();toast('Urutan provider disimpan');refresh()}catch(e){toast(e.message)}};
  put($('#orderBox'),el('legend',{},'Urutan provider'),
    el('div',{class:'xs muted'},'Scheduler dan pilihan "Otomatis (ikut urutan)" di Buat video mulai dari baris teratas yang siap, dan pindah ke baris berikutnya hanya kalau baris itu kena limit. Agent atau provider yang dipilih langsung hanya memakai dirinya sendiri. Provider custom memakai API key berbayar per pemakaian.'),
    o.default&&!dirty?el('div',{class:'alert warn'},'Urutan bawaan (belum disimpan)'):null,
    orderDraft.map((r,i)=>el('div',{class:'prov'},
      el('div',{},el('b',{},r.kind==='provider'?(provOf(r)||{}).label||r.name:r.name),' ',status(r),
        el('div',{class:'xs muted'},(i+1)+'. '+r.name+' ('+(r.model||'default')+')'+(r.kind==='provider'?' · provider custom':''))),
      el('div',{class:'set-row'},modelSel(r),
        el('button',{type:'button',class:'sm ghost','aria-label':'Naikkan '+r.name,disabled:i<1,onclick:()=>move(i,-1)},'▲'),
        el('button',{type:'button',class:'sm ghost','aria-label':'Turunkan '+r.name,disabled:i===orderDraft.length-1,onclick:()=>move(i,1)},'▼'),
        limited(r)&&ownMark(r)?el('button',{type:'button',class:'sm',onclick:()=>reset(r)},'Reset limit'):null,
        el('button',{type:'button',class:'sm ghost danger',onclick:()=>{orderDraft.splice(i,1);renderOrder()}},'Hapus')))),
    choices.length?el('div',{class:'set-row'},addSel,el('button',{type:'button',class:'sm',onclick:add},'Tambah')):null,
    dirty?el('div',{class:'xs warn'},'Ada perubahan yang belum disimpan'):null,
    el('div',{class:'set-row'},el('button',{type:'button',class:'sm primary',onclick:save},'Simpan urutan')));
}
const ACCT_AGENTS={codex:'Codex',claude:'Claude',devin:'Devin'};
function renderAccounts(){
  // Account buttons save on their own, like the provider ones; tokens only ever come back as a hint.
  const acc=settings.accounts,login=settings.account_login,running=!!login&&login.status==='running';
  const reload=async msg=>{const r=await fetch('/api/settings');settings=await r.json();renderAccounts();renderOrder();if(msg)toast(msg);refresh()};
  const act=async(path,body,msg)=>{try{await post('/api/account/'+path,body);await reload(msg)}catch(e){toast(e.message)}};
  const inp=(label,attrs)=>el('input',{autocomplete:'off',spellcheck:'false','aria-label':label,...attrs});
  const lbl=(t,i)=>el('label',{class:'field'},t,i);
  const rows=agent=>{const saved=acc[agent].filter(a=>!a.implicit);
    const move=(a,d)=>{const names=saved.map(x=>x.name),i=names.indexOf(a.name);[names[i],names[i+d]]=[names[i+d],names[i]];
      act('reorder',{agent,names},'Urutan akun disimpan')};
    return acc[agent].map(a=>{const i=saved.indexOf(a);return el('div',{class:'prov'},
      el('div',{},el('b',{},a.label),' ',a.limited_until?pill('limit sampai '+a.limited_until,'warn'):pill('siap','ok'),
        el('div',{class:'xs muted'},a.implicit?'Token atau API key dari .env, selalu dipakai terakhir':a.name+(a.hint?' · token '+a.hint:''))),
      el('div',{class:'set-row'},
        el('button',{type:'button',class:'sm ghost','aria-label':'Naikkan '+a.label,disabled:a.implicit||i<1,onclick:()=>move(a,-1)},'▲'),
        el('button',{type:'button',class:'sm ghost','aria-label':'Turunkan '+a.label,disabled:a.implicit||i===saved.length-1,onclick:()=>move(a,1)},'▼'),
        a.limited_until?el('button',{type:'button',class:'sm',onclick:()=>act('clear-limit',{agent,name:a.name},'Limit '+a.label+' direset')},'Reset limit'):null,
        a.implicit?null:el('button',{type:'button',class:'sm ghost danger',onclick:()=>{
          if(confirm('Hapus akun '+ACCT_AGENTS[agent]+' '+a.label+'? '+(agent==='claude'?'Tokennya ikut terhapus.':'Login-nya ikut terhapus.')))
            act('delete',{agent,name:a.name},'Akun dihapus')}},'Hapus')))})};
  const cx={name:inp('Nama akun Codex',{placeholder:'contoh: kerja'}),label:inp('Label akun Codex',{placeholder:'nama tampilan (opsional)'})};
  const dv={name:inp('Nama akun Devin',{placeholder:'contoh: tim'}),label:inp('Label akun Devin',{placeholder:'nama tampilan (opsional)'}),
    code:inp('Kode dari halaman Devin',{type:'password',autocomplete:'off',placeholder:'tempel kode dari halaman login'})};
  const cl={name:inp('Nama akun Claude',{placeholder:'contoh: pribadi'}),label:inp('Label akun Claude',{placeholder:'nama tampilan (opsional)'}),
    token:inp('Token Claude',{type:'password',autocomplete:'new-password',placeholder:'token dari claude setup-token'})};
  // The latest login shows under its own agent: Codex shows a one-time code, Devin asks for the code from its page.
  const sendCode=async()=>{const code=dv.code.value.trim();
    try{await post('/api/account/login-code',{name:login.account,code});dv.code.value='';toast('Kode dikirim; menunggu Devin')}catch(e){toast(e.message)}};
  dv.code.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();sendCode()}});
  const loginBox=agent=>!login||(login.agent||'codex')!==agent?null:running?el('div',{class:'auth-box wait'},
      el('div',{},el('span',{class:'dot pulse'}),' Menunggu login '+ACCT_AGENTS[agent]+' untuk akun '+login.account+'.'),
      login.url?el('a',{class:'btn primary sm',href:login.url,target:'_blank',rel:'noopener'},'Buka halaman login ',ic('ext')):el('span',{class:'xs'},'Menyiapkan link login…'),
      login.code?el('div',{},'Kode: ',el('code',{},login.code)):null,
      agent==='devin'?lbl('Kode dari halaman Devin',dv.code):null,
      agent==='devin'?el('div',{class:'set-row'},el('button',{type:'button',class:'sm primary',onclick:sendCode},'Kirim kode')):null):
    login.status==='failed'?el('div',{class:'auth-box fail'},el('b',{},'Login '+ACCT_AGENTS[agent]+' '+login.account+' gagal'),login.log?el('pre',{},login.log):null):null;
  const startLogin=async(agent,f)=>{
    try{await post('/api/account/login',{agent,name:f.name.value.trim(),label:f.label.value.trim()});await reload('Login '+ACCT_AGENTS[agent]+' dimulai')}catch(e){toast(e.message)}};
  put($('#acctBox'),el('legend',{},'Akun agent'),
    el('div',{class:'xs muted'},'Kalau satu akun kena limit pemakaian, produksi pindah ke akun berikutnya sesuai urutan.'),
    el('b',{class:'small'},'Codex'),
    acc.codex.length?rows('codex'):el('div',{class:'xs muted'},'Belum ada akun; memakai ~/.codex/auth.json dari host'),
    el('div',{class:'prov-form'},el('div',{class:'two'},lbl('Nama',cx.name),lbl('Label',cx.label)),loginBox('codex'),
      el('div',{class:'set-row'},el('button',{type:'button',class:'sm primary',disabled:running,onclick:()=>startLogin('codex',cx)},'Login akun Codex'))),
    el('b',{class:'small'},'Claude'),
    rows('claude'),
    el('div',{class:'prov-form'},el('div',{class:'two'},lbl('Nama',cl.name),lbl('Label',cl.label)),lbl('Token',cl.token),
      el('div',{class:'xs muted'},'Jalankan ',el('code',{},'claude setup-token'),' di laptop lalu tempel tokennya'),
      el('div',{class:'set-row'},el('button',{type:'button',class:'sm primary',onclick:()=>
        act('save',{agent:'claude',name:cl.name.value.trim(),label:cl.label.value.trim(),token:cl.token.value.trim()},'Akun Claude disimpan')},'Simpan akun Claude'))),
    el('b',{class:'small'},'Devin'),
    acc.devin.length?rows('devin'):el('div',{class:'xs muted'},'Belum ada akun Devin; tambahkan akun lalu masukkan Devin ke Urutan provider atau pilih Devin saat membuat video'),
    el('div',{class:'prov-form'},el('div',{class:'two'},lbl('Nama',dv.name),lbl('Label',dv.label)),loginBox('devin'),
      el('div',{class:'set-row'},el('button',{type:'button',class:'sm primary',disabled:running,onclick:()=>startLogin('devin',dv)},'Login akun Devin'))));
  // While a login runs, poll; re-render only when the login or the accounts change so typed fields survive.
  const poll=async()=>{
    if(!$('#setDlg').open)return;
    try{const r=await fetch('/api/settings');const j=await r.json();if(!j.ok)throw new Error(j.error||'Gagal');
      const key=x=>JSON.stringify([x.account_login,x.accounts]),changed=key(j)!==key(settings);
      settings.accounts=j.accounts;settings.account_login=j.account_login;
      if(!changed){renderAccounts.poll=setTimeout(poll,3000);return}
      renderAccounts();
      const who=ACCT_AGENTS[j.account_login.agent||'codex'];
      if(j.account_login.status!=='running'){toast(j.account_login.status==='done'?'Akun '+who+' ditambahkan':'Login '+who+' gagal');refresh()}
    }catch(e){toast(e.message);clearTimeout(renderAccounts.poll);renderAccounts.poll=setTimeout(poll,3000)}};
  clearTimeout(renderAccounts.poll);
  if(running)renderAccounts.poll=setTimeout(poll,3000);
}
function acctHint(){
  // Automatic mode: the first usable row of the order. Otherwise which account the chosen agent starts with
  // (codex/claude/devin only, not opencode or custom providers).
  if($('#agent').value==='auto'){const first=(state.order||{}).first;
    return put($('#acctHint'),first?el('span',{class:'muted'},'Mulai dengan: '+first):el('span',{class:'warn'},((state.order||{}).rows||[]).some(r=>r.state==='limit')?'Semua provider kena limit':'Tidak ada provider yang bisa dipakai'))}
  const list=(state.accounts||{})[$('#agent').value]||[],free=list.find(a=>!a.limited_until);
  put($('#acctHint'),!list.length?null:free?el('span',{class:'muted'},'Akun: '+free.label):
    el('span',{class:'warn'},'Semua akun kena limit sampai '+
      list.reduce((a,b)=>Date.parse(b.limited_until_iso)<Date.parse(a.limited_until_iso)?b:a).limited_until));
}
$('#settings').onclick=openSettings;
$('#setCancel').onclick=()=>$('#setDlg').close();
$('#setForm').onsubmit=async e=>{
  e.preventDefault();const values={};
  for(const s of settings.settings){const input=e.target.elements[s.key];if(!input)continue;const v=input.value.trim();
    if(!s.secret)values[s.key]=v;else if(v)values[s.key]=v;else if(cleared.has(s.key))values[s.key]=null}
  try{await post('/api/settings',{values});$('#setDlg').close();toast('Pengaturan disimpan');refresh()}catch(err){toast(err.message)}};
$('#profile').onchange=e=>{profile=e.target.value;try{localStorage.setItem('profile',profile)}catch(_){}openVideos.clear();state=null;refresh()};
const models={};  // agent -> model list, fetched once per page
const lastModel=a=>{try{return localStorage.getItem('model:'+a)||''}catch(e){return ''}};
const modelReq={};  // agent -> pending request, so several selects share one fetch
function fetchModels(agent){
  if(models[agent])return Promise.resolve(models[agent]);
  return modelReq[agent]||(modelReq[agent]=fetch('/api/models?agent='+encodeURIComponent(agent)).then(r=>r.json())
    .then(j=>{if(!j.ok)throw new Error(j.error||'Gagal memuat model');if(j.models.length)models[agent]=j.models;return j.models})
    .catch(e=>{toast(e.message);return []}).finally(()=>delete modelReq[agent]));
}
async function loadModels(){
  const agent=$('#agent').value,sel=$('#model');
  // Automatic mode takes each row's model from the order.
  $('#modelField').hidden=agent==='auto';
  if(!agent||agent==='auto'||sel.dataset.for===agent)return;
  sel.dataset.for=agent;sel.disabled=true;put(sel,el('option',{value:''},'Memuat daftar model…'));
  const list=await fetchModels(agent);
  if($('#agent').value!==agent)return;
  // A custom provider has no default of its own, so its first model is preselected.
  put(sel,agent.startsWith('provider:')?null:el('option',{value:''},'Default '+agent),list.map(m=>el('option',{value:m},m)));
  if(list.includes(lastModel(agent)))sel.value=lastModel(agent);
  sel.disabled=false;
}
$('#agent').onchange=()=>{loadModels();acctHint()};
$('#model').onchange=e=>{try{localStorage.setItem('model:'+$('#agent').value,e.target.value)}catch(_){}};
$('#go').onclick=async()=>{const agent=$('#agent').value,model=agent==='auto'?'':$('#model').value,count=+$('#count').value,request=$('#request').value.trim();
  const who=$('#agent').selectedOptions[0]?.textContent||agent;
  if(!confirm('Buat '+count+' video untuk '+current().label+' dengan '+who+(model?' ('+model+')':'')+(request?' dari prompt kamu':'')+'? Memakai kuota agent dan kredit ElevenLabs.'))return;
  try{await post('/api/generate',{agent,model,count,request});$('#request').value='';toast('Produksi dimulai');refresh()}catch(e){toast(e.message)}};
refresh();setInterval(refresh,4000);
</script>
</body>
</html>
'''


def start_scheduler():
    """Run the daily loop in this process, unless another app on this folder already does."""
    global _scheduler_lock
    OUTPUTS.mkdir(parents=True, exist_ok=True)
    _scheduler_lock = (OUTPUTS / 'scheduler.lock').open('w')
    try:
        fcntl.flock(_scheduler_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print('Scheduler already runs in another app instance; not starting it here', flush=True)
        return False
    threading.Thread(target=daily.loop, kwargs={'enabled': scheduler_enabled, 'log_path': OUTPUTS / 'scheduler.log'},
                     daemon=True).start()
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--host', default='127.0.0.1', help='Bind address; the container uses 0.0.0.0 behind a 127.0.0.1 port')
    args = parser.parse_args()
    global SCHEDULER_HERE
    SCHEDULER_HERE = start_scheduler()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f'Studio Berita: http://127.0.0.1:{args.port}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
