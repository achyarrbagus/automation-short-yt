#!/usr/bin/env python3
"""Local web UI: generate videos, watch progress, review results, upload and control the scheduler.

Runs on the host (not in Docker) and drives the same `docker compose` commands used manually.
Listens on 127.0.0.1 only; meant for a single local user.
"""
import argparse
import datetime as dt
import json
import mimetypes
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
OUTPUTS = ROOT / 'outputs'
JOBS = OUTPUTS / 'ui-jobs.json'
ZONE = ZoneInfo('Asia/Jakarta')
AGENTS = ('claude', 'codex', 'opencode')
COMPOSE = ['docker', 'compose', '--profile', 'automation']
EXIT_MARK = 'UI_EXIT'
sys.path.insert(0, str(ROOT / 'scripts'))
from validate_video import validate  # noqa: E402

_lock = threading.Lock()
_cache = {}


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


def start_job(kind, command, log, **info):
    """Run command detached; the shell appends the exit code so status survives UI restarts."""
    log.parent.mkdir(parents=True, exist_ok=True)
    shell = f'{shlex.join(command)}; echo "{EXIT_MARK} $?"'
    with log.open('a', encoding='utf-8') as f:
        f.write(f'$ {shlex.join(command)}\n')
        f.flush()
        proc = subprocess.Popen(['sh', '-c', shell], cwd=ROOT, stdout=f, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, start_new_session=True)
    job = {'id': f'{kind}-{int(time.time() * 1000)}', 'kind': kind, 'pid': proc.pid,
           'log': rel(log), 'started': now().isoformat(timespec='seconds'), **info}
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


def job_status(job):
    log = ROOT / job['log']
    text = log.read_text(encoding='utf-8', errors='replace') if log.exists() else ''
    match = re.search(rf'^{EXIT_MARK} (\d+)$', text, re.M)
    if match:
        code = int(match.group(1))
        return ('done' if code == 0 else 'failed'), code
    if pid_alive(job['pid']):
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
    for name in ('upload-state.json', 'private-test-state.json'):
        state = read_json(story / name) if (story / name).exists() else None
        if state:
            uploads[name] = state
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
        'uploading': bool(running_job(lambda j: j['kind'] == 'upload' and j.get('manifest') == rel(manifest))),
    })
    return info


def batch_dirs():
    dirs = []
    for day in sorted(OUTPUTS.glob('[0-9][0-9][0-9][0-9]-*'), reverse=True):
        for d in [day, *sorted(day.glob('batch-*'))]:
            if any(d.glob('story-*')) or (d / 'production.log').exists():
                dirs.append(d)
    for archived in sorted(OUTPUTS.glob('archive-*/*')):
        if any(archived.glob('story-*')):
            dirs.append(archived)
    return dirs


def batches():
    jobs = {j.get('batch_dir'): j for j in load_jobs() if j['kind'] == 'generate'}
    result = []
    for d in batch_dirs():
        r = rel(d)
        stories = [story_info(s) for s in sorted(d.glob('story-*')) if s.is_dir()]
        job = jobs.get(r)
        status, code = job_status(job) if job else (None, None)
        log = d / 'production.log'
        last = max((p.stat().st_mtime for p in own_files(d)), default=d.stat().st_mtime)
        if not status:
            if stories and all(s.get('title') for s in stories):
                status = 'done'
            elif log.exists() and time.time() - last < 900:
                status = 'running'
            else:
                status = 'stopped'
        result.append({
            'path': r, 'name': d.name if d.name.startswith('batch-') else r,
            'archived': r.startswith('outputs/archive-'),
            'agent': (job or {}).get('agent') or agent_from_log(log),
            'started': (job or {}).get('started'),
            'updated': dt.datetime.fromtimestamp(last, ZONE).isoformat(timespec='seconds'),
            'status': status, 'exit_code': code,
            'log': tail(ROOT / job['log']) if job and status in ('failed', 'stopped') else '',
            'stories': stories,
        })
    return result


def own_files(d):
    """Files of one batch; a day folder must not count its batch-* subfolders."""
    for p in d.rglob('*'):
        if p.is_file() and not any(part.startswith('batch-') for part in p.relative_to(d).parts[:-1]):
            yield p


def agent_from_log(log):
    try:
        first = log.open(encoding='utf-8').readline()
    except OSError:
        return None
    return first.split(':', 1)[1].strip() if first.startswith('Agent:') else None


def uploads_log():
    out = []
    for job in reversed(load_jobs()):
        if job['kind'] != 'upload':
            continue
        status, code = job_status(job)
        out.append({'manifest': job['manifest'], 'mode': job['mode'], 'status': status, 'exit_code': code,
                    'started': job['started'], 'log': tail(ROOT / job['log'], 6)})
    return out[:10]


# ---------- scheduler ----------

def env_value(key, default=None):
    env = ROOT / '.env'
    if env.exists():
        for line in env.read_text(encoding='utf-8').splitlines():
            if line.startswith(key + '='):
                return line.split('=', 1)[1].strip() or default
    return os.environ.get(key, default)


def docker(*args, timeout=30):
    try:
        return subprocess.run(['docker', *args], cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as error:
        return subprocess.CompletedProcess(args, 1, '', str(error))


def scheduler():
    ps = docker('compose', '--profile', 'scheduler', 'ps', '-a', '--format', 'json', 'scheduler')
    state = 'tidak ada'
    for line in ps.stdout.splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        state = item.get('State', state)
    own = f'{ROOT.name}-scheduler-1'
    others = [n for n in docker('ps', '--format', '{{.Names}}').stdout.split()
              if n.endswith('-scheduler-1') and n != own]
    last = read_json(OUTPUTS / 'scheduler-state.json') or {}
    hour = int(env_value('AUTOMATION_HOUR', '8'))
    today = now().date().isoformat()
    runs_now = now().hour >= hour and last.get('date') != today
    return {'state': state, 'last': last, 'agent': env_value('AUTOMATION_AGENT', 'codex'), 'hour': hour,
            'others': others, 'runs_immediately': runs_now}


def scheduler_action(action):
    if action == 'start':
        if scheduler()['others']:
            raise ValueError('Scheduler lain sedang jalan; matikan dulu supaya tidak ada upload ganda')
        result = docker('compose', '--profile', 'scheduler', 'up', '-d', 'scheduler', timeout=300)
    else:
        result = docker('compose', '--profile', 'scheduler', 'stop', 'scheduler', timeout=120)
    if result.returncode:
        raise ValueError((result.stderr or result.stdout).strip()[-500:])


# ---------- actions ----------

def generate(agent, count):
    if agent not in AGENTS or count not in (1, 3):
        raise ValueError('Agent atau jumlah tidak valid')
    if running_job(lambda j: j['kind'] == 'generate'):
        raise ValueError('Masih ada produksi yang berjalan; tunggu selesai dulu')
    stamp = now()
    batch = f'ui-{agent}-{stamp:%H%M%S}'
    batch_dir = OUTPUTS / stamp.date().isoformat() / f'batch-{batch}'
    command = [*COMPOSE, 'run', '--rm', 'automation', '--date', stamp.date().isoformat(),
               '--batch', batch, '--agent', agent] + (['--single'] if count == 1 else [])
    return start_job('generate', command, batch_dir / 'ui-run.log', agent=agent, count=count,
                     batch_dir=rel(batch_dir))


def upload(manifest_rel, mode):
    flags = {'private': ['--private-test'], 'schedule': [], 'public': ['--public-now']}
    if mode not in flags:
        raise ValueError('Mode upload tidak valid')
    manifest = inside_outputs(manifest_rel)
    if manifest.name != 'manifest.json' or not manifest.is_file():
        raise ValueError('Manifest tidak ditemukan')
    if manifest_rel.startswith('outputs/archive-'):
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
    command = [*COMPOSE, 'run', '--rm', '--entrypoint', 'python', 'automation',
               'scripts/upload_youtube.py', *flags[mode], manifest_rel]
    return start_job('upload', command, manifest.with_name('ui-upload.log'), manifest=manifest_rel, mode=mode)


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
            return self.send_json({'now': now().isoformat(timespec='seconds'), 'agents': AGENTS,
                                   'batches': batches(), 'uploads': uploads_log(), 'scheduler': scheduler()})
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
            if self.path == '/api/generate':
                job = generate(data.get('agent'), int(data.get('count', 1)))
                return self.send_json({'ok': True, 'job': job})
            if self.path == '/api/upload':
                job = upload(str(data.get('manifest', '')), data.get('mode'))
                return self.send_json({'ok': True, 'job': job})
            if self.path == '/api/scheduler':
                action = data.get('action')
                if action not in ('start', 'stop'):
                    raise ValueError('Aksi scheduler tidak valid')
                scheduler_action(action)
                return self.send_json({'ok': True})
            self.send_error(404)
        except (ValueError, TypeError, json.JSONDecodeError) as error:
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
:root{--bg:#f6f5f1;--panel:#fff;--ink:#1c1b19;--muted:#6b6862;--line:#e3e0d8;--accent:#2f5bd3;--ok:#1f8a4c;--warn:#b26a00;--bad:#c23b31;--chip:#efede7}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#141412;--panel:#1d1c1a;--ink:#edebe6;--muted:#9a968e;--line:#2f2d29;--accent:#7f9cff;--ok:#4cc583;--warn:#f0a83c;--bad:#ff7a6e;--chip:#272623}}
:root[data-theme="dark"]{--bg:#141412;--panel:#1d1c1a;--ink:#edebe6;--muted:#9a968e;--line:#2f2d29;--accent:#7f9cff;--ok:#4cc583;--warn:#f0a83c;--bad:#ff7a6e;--chip:#272623}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
main{max-width:1100px;margin:0 auto;padding:24px 16px 64px}
h1{font-size:22px;margin:0}
h2{font-size:15px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin:32px 0 12px}
header{display:flex;flex-wrap:wrap;gap:16px;align-items:center;justify-content:space-between}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px}
.row{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
select,button{font:inherit;border-radius:8px;border:1px solid var(--line);background:var(--panel);color:var(--ink);padding:7px 12px}
button{cursor:pointer}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600}
button.danger{border-color:var(--bad);color:var(--bad)}
button:disabled{opacity:.5;cursor:not-allowed}
.muted{color:var(--muted)}
.small{font-size:13px}
.chip{display:inline-block;padding:2px 9px;border-radius:999px;background:var(--chip);font-size:12px;font-weight:600}
.ok{color:var(--ok)}.warn{color:var(--warn)}.bad{color:var(--bad)}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px;background:var(--muted)}
.dot.on{background:var(--ok)}
.batch{margin-bottom:12px}
.batch-head{display:flex;flex-wrap:wrap;gap:8px 14px;align-items:baseline}
.batch-head b{font-size:16px}
.stages{display:flex;flex-wrap:wrap;gap:4px;margin:8px 0}
.stage{font-size:12px;padding:2px 8px;border-radius:6px;background:var(--chip);color:var(--muted)}
.stage.done{background:color-mix(in srgb,var(--ok) 18%,transparent);color:var(--ok)}
.story{display:grid;grid-template-columns:180px 1fr;gap:16px;border-top:1px solid var(--line);padding-top:12px;margin-top:12px}
.story video,.story img{width:180px;aspect-ratio:9/16;object-fit:cover;border-radius:8px;background:#000}
.story h3{margin:0 0 6px;font-size:16px}
.sources a{color:var(--accent);word-break:break-all}
pre{white-space:pre-wrap;word-break:break-word;background:var(--chip);border-radius:8px;padding:10px;font-size:12px;margin:8px 0 0;max-height:200px;overflow:auto}
#toast{position:fixed;left:50%;bottom:20px;transform:translateX(-50%);background:var(--ink);color:var(--bg);padding:10px 16px;border-radius:10px;display:none;max-width:90vw}
details summary{cursor:pointer;color:var(--muted);font-size:13px}
@media (max-width:640px){.story{grid-template-columns:1fr}.story video,.story img{width:100%;max-width:320px}}
</style>
</head>
<body>
<main>
<header>
  <h1>Studio Berita</h1>
  <span class="muted small" id="clock"></span>
</header>

<h2>Buat video</h2>
<div class="panel row">
  <label>Agent <select id="agent"></select></label>
  <label>Jumlah <select id="count"><option value="1">1 video</option><option value="3">3 video</option></select></label>
  <button class="primary" id="go">Buat video</button>
  <span class="muted small">Hasil disimpan lokal; tidak ada yang diunggah otomatis.</span>
</div>

<h2>Scheduler harian</h2>
<div class="panel" id="sched"></div>

<h2>Produksi</h2>
<div id="batches"></div>

<h2>Riwayat upload</h2>
<div class="panel" id="uploads"></div>
</main>
<div id="toast"></div>
<script>
const STAGES=['naskah','narasi','treatment','scene','render','manifest','final'];
const STATUS={running:['⏳ berjalan','warn'],done:['✅ selesai','ok'],failed:['❌ gagal','bad'],stopped:['⏹ terhenti','bad']};
const $=s=>document.querySelector(s);
function el(tag,attrs={},...kids){const e=document.createElement(tag);for(const[k,v]of Object.entries(attrs)){if(k==='class')e.className=v;else if(k.startsWith('on'))e.addEventListener(k.slice(2),v);else if(v!==null&&v!==undefined&&v!==false)e.setAttribute(k,v===true?'':v)}for(const k of kids.flat()){if(k===null||k===undefined||k===false)continue;e.append(k.nodeType?k:document.createTextNode(String(k)))}return e}
function toast(msg){const t=$('#toast');t.textContent=msg;t.style.display='block';clearTimeout(toast.t);toast.t=setTimeout(()=>t.style.display='none',5000)}
async function post(url,body){const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json','X-Requested-With':'ui'},body:JSON.stringify(body)});const j=await r.json().catch(()=>({ok:false,error:'HTTP '+r.status}));if(!j.ok)throw new Error(j.error||'Gagal');return j}
const media=p=>'/media?path='+encodeURIComponent(p);
const fmtTime=s=>s?new Date(s).toLocaleString('id-ID',{timeZone:'Asia/Jakarta',dateStyle:'short',timeStyle:'short'}):'';
let state=null, openVideos=new Set();

function renderScheduler(s){
  const on=s.state==='running';
  const last=s.last&&s.last.date?`${s.last.date} · ${s.last.status}${s.last.exit_code!==undefined?' (exit '+s.last.exit_code+')':''}`:'belum pernah';
  const btn=on?el('button',{class:'danger',onclick:()=>schedAct('stop')},'Matikan'):el('button',{onclick:()=>schedAct('start'),disabled:s.others.length>0},'Nyalakan');
  $('#sched').replaceChildren(
    el('div',{class:'row'},el('span',{},el('span',{class:'dot'+(on?' on':'')}),on?'Jalan':'Mati ('+s.state+')'),
      el('span',{class:'muted small'},`produksi tiap hari ${String(s.hour).padStart(2,'0')}.00 WIB · agent ${s.agent} · upload terjadwal otomatis`),btn),
    el('div',{class:'small muted'},'Terakhir: '+last),
    s.others.length?el('div',{class:'small bad'},'Scheduler lain sedang jalan ('+s.others.join(', ')+'). Matikan dulu supaya tidak ada upload ganda.'):'');
}
async function schedAct(action){
  const s=state.scheduler;
  if(action==='start'){
    let msg='Nyalakan scheduler? Setiap hari pukul '+s.hour+'.00 WIB ia membuat 3 video dengan agent '+s.agent+' dan menjadwalkan upload public ke YouTube.';
    if(s.runs_immediately)msg+='\n\nPERHATIAN: hari ini belum jalan dan sudah lewat '+s.hour+'.00, jadi produksi + upload langsung dimulai begitu dinyalakan.';
    if(!confirm(msg))return;
  }
  try{await post('/api/scheduler',{action});toast(action==='start'?'Scheduler dinyalakan':'Scheduler dimatikan');refresh()}catch(e){toast(e.message)}
}

function renderStory(s,batch){
  const done=new Set(s.stages);
  const stages=el('div',{class:'stages'},STAGES.map(n=>el('span',{class:'stage'+(done.has(n)?' done':'')},n)));
  if(!s.title)return el('div',{class:'story'},el('div',{class:'muted small'},s.path.split('/').pop()),el('div',{},stages));
  const key=s.video;
  const thumb=s.video?(openVideos.has(key)?el('video',{src:media(s.video),controls:true,preload:'metadata',poster:s.poster?media(s.poster):null}):
      el(s.poster?'img':'div',{src:s.poster?media(s.poster):null,alt:'',class:'thumb',style:s.poster?null:'width:180px;aspect-ratio:9/16;background:var(--chip);border-radius:8px'})):
      el('div',{class:'muted small',style:'width:180px'},'(video tidak ada di sini)');
  const up=s.uploads['upload-state.json'], priv=s.uploads['private-test-state.json'];
  const upInfo=[];
  if(up)upInfo.push(el('span',{class:'chip'},up.status+(up.video_id?' ':'')),up.video_id?el('a',{href:'https://youtu.be/'+up.video_id,target:'_blank',rel:'noopener'},'youtu.be/'+up.video_id):el('span',{class:'warn small'},' status tidak pasti, cek YouTube Studio'));
  if(priv)upInfo.push(el('span',{class:'chip'},'private test'),priv.video_id?el('a',{href:'https://youtu.be/'+priv.video_id,target:'_blank',rel:'noopener'},'youtu.be/'+priv.video_id):null);
  const canUpload=!batch.archived&&s.video&&s.valid==='ok'&&!s.uploading;
  const actions=el('div',{class:'row',style:'margin-top:8px'},
    s.video?el('button',{onclick:()=>{openVideos.has(key)?openVideos.delete(key):openVideos.add(key);render()}},openVideos.has(key)?'Tutup video':'▶ Putar'):null,
    canUpload&&!priv&&!up?el('button',{onclick:()=>doUpload(s,'private')},'Upload private'):null,
    canUpload&&!up?el('button',{onclick:()=>doUpload(s,'schedule')},'Jadwalkan'):null,
    canUpload&&!up?el('button',{class:'primary',onclick:()=>doUpload(s,'public')},'Upload public'):null,
    s.uploading?el('span',{class:'warn small'},'⏳ mengunggah…'):null);
  return el('div',{class:'story'},thumb,el('div',{},
    el('h3',{},s.title),
    el('div',{class:'small muted'},[s.duration?s.duration+' detik':null,s.publish_at?'jadwal manifest: '+fmtTime(s.publish_at):null].filter(Boolean).join(' · ')),
    el('div',{class:'small'},s.valid==='ok'?el('span',{class:'ok'},'✓ validasi lolos'):el('span',{class:'bad'},'✗ '+s.valid)),
    upInfo.length?el('div',{class:'row small',style:'margin-top:4px'},upInfo):null,
    actions,
    s.sources.length?el('details',{style:'margin-top:8px'},el('summary',{},s.sources.length+' sumber'),el('ul',{class:'sources small'},s.sources.map(u=>el('li',{},el('a',{href:u,target:'_blank',rel:'noopener'},u))))):null,
    stages));
}
async function doUpload(s,mode){
  const label={private:'PRIVATE (tidak terlihat publik)',schedule:'TERJADWAL, tayang public '+fmtTime(s.publish_at),public:'PUBLIC SEKARANG, langsung tayang di channel'}[mode];
  if(!confirm('Upload "'+s.title+'" sebagai '+label+'?'))return;
  try{await post('/api/upload',{manifest:s.manifest,mode});toast('Upload dimulai');refresh()}catch(e){toast(e.message)}
}

function render(){
  if(!state)return;
  $('#clock').textContent='WIB '+fmtTime(state.now);
  const agentSel=$('#agent');
  if(!agentSel.options.length)state.agents.forEach(a=>agentSel.append(el('option',{value:a},a)));
  const running=state.batches.some(b=>b.status==='running'&&!b.archived);
  $('#go').disabled=running;$('#go').textContent=running?'Produksi sedang berjalan…':'Buat video';
  renderScheduler(state.scheduler);
  const live=state.batches.filter(b=>!b.archived), arch=state.batches.filter(b=>b.archived);
  const card=b=>{const[label,cls]=STATUS[b.status]||[b.status,''];return el('div',{class:'panel batch'},
    el('div',{class:'batch-head'},el('b',{},b.name),el('span',{class:cls},label+(b.exit_code?' (exit '+b.exit_code+')':'')),
      b.agent?el('span',{class:'chip'},b.agent):null,el('span',{class:'muted small'},'update terakhir '+fmtTime(b.updated))),
    b.log?el('pre',{},b.log):null,
    b.stories.length?b.stories.map(s=>renderStory(s,b)):el('div',{class:'muted small'},b.status==='running'?'Riset & naskah…':'Belum ada cerita'))};
  $('#batches').replaceChildren(...(live.length?live.map(card):[el('div',{class:'panel muted'},'Belum ada produksi.')]),
    arch.length?el('details',{},el('summary',{},'Arsip dari checkout utama ('+arch.length+')'),...arch.map(card)):'');
  $('#uploads').replaceChildren(...(state.uploads.length?state.uploads.map(u=>{const[label,cls]=STATUS[u.status]||[u.status,''];
    return el('div',{style:'margin-bottom:10px'},el('div',{class:'row small'},el('span',{class:cls},label),el('span',{class:'chip'},u.mode),el('span',{class:'muted'},u.manifest),el('span',{class:'muted'},fmtTime(u.started))),u.log?el('pre',{},u.log):null)}):
    [el('div',{class:'muted small'},'Belum ada upload dari UI.')]));
}
async function refresh(){
  try{const r=await fetch('/api/state');state=await r.json();
    // Keep playing videos untouched: only re-render when nothing is playing.
    if(![...document.querySelectorAll('video')].some(v=>!v.paused))render();
  }catch(e){$('#clock').textContent='server tidak terhubung'}
}
$('#go').onclick=async()=>{const agent=$('#agent').value,count=+$('#count').value;
  if(!confirm('Buat '+count+' video dengan '+agent+'? Memakai kuota agent dan kredit ElevenLabs.'))return;
  try{await post('/api/generate',{agent,count});toast('Produksi dimulai');refresh()}catch(e){toast(e.message)}};
refresh();setInterval(refresh,4000);
</script>
</body>
</html>
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8765)
    args = parser.parse_args()
    server = ThreadingHTTPServer(('127.0.0.1', args.port), Handler)
    print(f'Studio Berita: http://127.0.0.1:{args.port}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
