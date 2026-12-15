import ipaddress
import io
import hmac
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
import tempfile
import zipfile
import math
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, abort, jsonify, request, send_file, session, redirect
import project_bundle
import recovery
import cleanup
import dependencies
import hardware
import queue_eta

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get('RENDER_DATA', ROOT / 'data'))
DATA.mkdir(parents=True, exist_ok=True)
if __name__ == '__main__' and os.name == 'nt':
    import msvcrt
    # Keep a lifetime lock so starting the launcher twice cannot create two workers.
    instance_lock = (DATA / 'server.lock').open('a+b')
    instance_lock.write(b'0')
    instance_lock.flush()
    instance_lock.seek(0)
    try:
        msvcrt.locking(instance_lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        raise SystemExit('Render desk is already running at http://127.0.0.1:7860')
if __name__ == '__main__' and os.name != 'nt':
    import fcntl
    instance_lock = (DATA / 'server.lock').open('a+b')
    try:
        fcntl.flock(instance_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit('Render desk is already running for this data directory.')
CONFIG = DATA / 'config.json'
if not CONFIG.exists():
    CONFIG.write_text(json.dumps({'password': secrets.token_urlsafe(18), 'secret': secrets.token_hex(32)}))
config = json.loads(CONFIG.read_text())
app = Flask(__name__, static_folder='static')
app.secret_key = config['secret']
app.config.update(MAX_CONTENT_LENGTH=9 * 1024 * 1024, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Strict')
lock = threading.RLock()
active_ids = set()
importing_ids = set()
run_started = None
run_frames = 0
run_finished = None
attempts = {}
STATE = DATA / 'queue.json'
state = json.loads(STATE.read_text()) if STATE.exists() else {'paused': True, 'jobs': []}
state['paused'] = True
state.setdefault('file_completions', 0)
state.setdefault('queue_completions', 0)
state.setdefault('parallel_jobs', 1)
state.setdefault('global_settings', {})
state.setdefault('zip_threshold', 10)
state.setdefault('cleanup', dict(cleanup.DEFAULTS))
for job in state['jobs']:
    job.pop('preview_building', None)
    if job.get('delete_requested'):
        job['status'] = 'delete_pending'
    if job['status'] in ('rendering', 'stopping', 'encoding', 'finalizing'):
        job.update(status='stopped', error='Server stopped. Resume will validate saved frames.')

schema_lock = threading.Lock()
schema_cache = None

def encoding_schema():
    global schema_cache
    with schema_lock:
        if schema_cache is None:
            blender = blender_path()
            if not blender:
                raise RuntimeError('Install Blender before opening encoding settings.')
            target = DATA / 'encoding-schema.json'
            result = subprocess.run([blender, '--background', '--factory-startup', '--disable-autoexec',
                '--python-exit-code', '1', '--python', str(ROOT / 'encoding_schema.py'), '--', str(target)],
                capture_output=True, timeout=60, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if result.returncode:
                raise RuntimeError('Could not read encoding options from Blender.')
            schema_cache = json.loads(target.read_text())
        return schema_cache

def save():
    tmp = STATE.with_suffix('.tmp')
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE)

def blender_path():
    return dependencies.find('blender')


def private_address(value):
    try:
        address = ipaddress.ip_address(value)
        address = getattr(address, 'ipv4_mapped', None) or address
        networks = ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16',
                    '127.0.0.0/8', '::1/128', 'fc00::/7', 'fe80::/10')
        return any(address in ipaddress.ip_network(network) for network in networks)
    except ValueError:
        return False


def local_access():
    # Tunnel connections originate locally too, so also require a private Host
    # and reject proxy headers. This avoids trusting a public tunnel's peer IP.
    host = urlsplit(request.host_url).hostname
    return (private_address(request.remote_addr)
            and (host == 'localhost' or private_address(host))
            and not any(key.lower().startswith(('cf-', 'x-forwarded-'))
                        or key.lower() in ('forwarded', 'x-real-ip') for key in request.headers.keys()))


def auth(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if local_access():
            session.setdefault('csrf', secrets.token_hex(24))
        elif not session.get('authenticated'):
            abort(401)
        if request.method != 'GET' and not hmac.compare_digest(request.headers.get('X-CSRF-Token', ''), session.get('csrf', 'missing')):
            abort(403)
        return fn(*args, **kwargs)
    return wrapper

@app.get('/api/encoding-options')
@auth
def encoding_options():
    return jsonify(encoding_schema())

@app.post('/api/cleanup')
@auth
def clean_storage():
    with lock:
        count = cleanup.collect(DATA, state, active_ids | importing_ids)
        save()
    return jsonify(deleted=count)

@app.after_request
def headers(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Referrer-Policy'] = 'no-referrer'
    response.headers['Cache-Control'] = 'no-store'
    return response

@app.get('/')
def index():
    return send_file(ROOT / 'static/index.html')

@app.post('/api/login')
def login():
    # Deliberately ignore forwarded addresses: the tunnel must not bypass throttling.
    now = time.time()
    recent = attempts.setdefault(request.remote_addr, [])
    recent[:] = [t for t in recent if now - t < 60]
    if len(recent) >= 10:
        abort(429)
    recent.append(now)
    if not hmac.compare_digest(str((request.get_json(silent=True) or {}).get('password', '')), config['password']):
        abort(401)
    session.clear()
    session.update(authenticated=True, csrf=secrets.token_hex(24))
    return jsonify(csrf=session['csrf'])

@app.get('/api/state')
@auth
def status():
    with lock:
        jobs = [{**j, 'has_frames': (DATA / j['id'] / 'frames.zip').exists(), 'can_preview': j['status'] == 'completed'} for j in state['jobs'] if not j.get('hidden') or request.args.get('include_hidden') == '1']
        return jsonify(eta=queue_eta.estimate(state['jobs'], state['parallel_jobs'], state['paused']), local_access=local_access(), paused=state['paused'], jobs=jobs, zip_threshold=state['zip_threshold'],
                       file_completions=state['file_completions'], queue_completions=state['queue_completions'],
                       parallel_jobs=state['parallel_jobs'], active_count=len(active_ids),
                       queue_fps=(run_frames / max(.001, (run_finished or time.monotonic()) - run_started)
                                  if run_frames and run_started else None),
                       global_settings=state['global_settings'], cleanup=state['cleanup'],
                       completed_count=sum(j['status'] == 'completed' for j in state['jobs']), blender=blender_path(), csrf=session['csrf'])

@app.post('/api/logout')
@auth
def logout():
    session.clear()
    return jsonify(ok=True)

# A single revocable capability per server. The fragment stays out of access logs.
agent_digest = None
agent_expiry = 0


@app.post('/api/agent-link')
@auth
def agent_link():
    global agent_digest, agent_expiry
    with lock:
        if request.get_json().get('revoke'):
            agent_digest = None
            return jsonify(revoked=True)
        token = secrets.token_urlsafe(32)
        agent_digest = hashlib.sha256(token.encode()).hexdigest()
        agent_expiry = time.time() + 86400
        return jsonify(token=token, expires=agent_expiry)


@app.get('/agent')
def agent_instructions():
    return app.response_class("""Render Desk HTTP API v1
Use the original shared URL. The text after # is your secret token.
Send Authorization: Bearer TOKEN on every request below to the same origin.
Never print the token. No cookies or login needed. Use a local HTTP client with file access.
1. POST /agent/uploads JSON {"name":"scene.blend","size":12345} with actual byte size.
   A .zip with one .blend and relative assets also works. Read id from JSON.
2. PUT /agent/uploads/ID?offset=0 with raw bytes, at most 8388608 bytes per request.
   Repeat sequentially with returned offset until the entire file is sent.
3. POST /agent/uploads/ID/finish with {}. If importing, poll GET /agent/uploads/ID/status
   until ready is true. Uploads join the queue and may run immediately if already running.
4. When asked to render, POST /agent/start with {} to start this link's waiting jobs.
   A 409 means the owner must start the shared queue manually.
5. GET /agent/jobs/ID every 10 seconds for status, frame, end and error.
   On completed, GET /agent/jobs/ID/video?download=1 to save the video.
   On failed or stopped, report the status to the owner.
Use Content-Type: application/json for POST. Links expire after 24 hours or server restart.
""", mimetype='text/plain')


def agent_auth(fn):
    @wraps(fn)
    def checked(*args, **kwargs):
        header = request.headers.get('Authorization', '')
        digest = hashlib.sha256(header.removeprefix('Bearer ').encode()).hexdigest()
        with lock:
            if (not header.startswith('Bearer ') or not agent_digest or time.time() >= agent_expiry
                    or not hmac.compare_digest(digest, agent_digest)):
                abort(401)
            ident = kwargs.get('ident')
            if ident:
                marker = folder_for(ident) / 'agent-owner'
                if not marker.is_file() or marker.read_text() != digest:
                    abort(404)
        return fn(digest, *args, **kwargs)
    return checked


@app.post('/agent/uploads')
@agent_auth
def agent_upload(digest):
    response = upload_begin.__wrapped__()
    (DATA / response.get_json()['id'] / 'agent-owner').write_text(digest)
    return response


@app.put('/agent/uploads/<ident>')
@agent_auth
def agent_chunk(digest, ident):
    return upload_chunk.__wrapped__(ident)


@app.post('/agent/uploads/<ident>/finish')
@agent_auth
def agent_finish(digest, ident):
    return upload_finish.__wrapped__(ident)


@app.get('/agent/uploads/<ident>/status')
@agent_auth
def agent_import_status(digest, ident):
    return upload_status.__wrapped__(ident)


@app.get('/agent/jobs/<ident>')
@agent_auth
def agent_status(digest, ident):
    with lock:
        job = next((j for j in state['jobs'] if j['id'] == ident), None)
        if not job:
            abort(404)
        return jsonify({key: job.get(key) for key in ('id','name','status','frame','start','end','error')})


@app.get('/agent/jobs/<ident>/video')
@agent_auth
def agent_video(digest, ident):
    return video.__wrapped__(ident)


@app.post('/agent/start')
@agent_auth
def agent_start(digest):
    global run_started, run_frames, run_finished
    with lock:
        if state['paused']:
            waiting = [j for j in state['jobs'] if j['status'] == 'queued']
            if not waiting or active_ids:
                abort(409)
            for job in waiting:
                marker = DATA / job['id'] / 'agent-owner'
                if not marker.exists() or marker.read_text() != digest:
                    abort(409)
            run_started, run_frames, run_finished = time.monotonic(), 0, None
            state['paused'] = False
            save()
    return jsonify(ok=True)


@app.post('/api/uploads')
@auth
def upload_begin():
    body = request.get_json()
    name = str(body.get('name', ''))
    size = int(body.get('size', 0))
    if not name.lower().endswith(('.blend', '.zip')) or size < 12 or size > 100 * 1024**3:
        abort(400, 'Choose a .blend or project ZIP, up to 100 GiB.')
    ident = uuid.uuid4().hex
    folder = DATA / ident
    folder.mkdir()
    (folder / 'upload.json').write_text(json.dumps({'name': name[:240], 'size': size}))
    (folder / 'project.part').touch()
    return jsonify(id=ident)

def folder_for(ident):
    if not re.fullmatch('[a-f0-9]{32}', ident):
        abort(404)
    folder = DATA / ident
    if not folder.is_dir():
        abort(404)
    return folder

@app.put('/api/uploads/<ident>')
@auth
def upload_chunk(ident):
    folder = folder_for(ident)
    with lock:
        part = folder / 'project.part'
        if not part.exists():
            abort(409)
        meta = json.loads((folder / 'upload.json').read_text())
        offset = int(request.args.get('offset', '-1'))
        chunk = request.get_data()
        if offset != part.stat().st_size or not chunk or offset + len(chunk) > meta['size']:
            abort(409, 'Upload offset or size mismatch.')
        with part.open('ab') as file:
            file.write(chunk)
        return jsonify(offset=part.stat().st_size)

def enqueue_project(folder, name, size, **source):
    with lock:
        state['jobs'].append(dict(id=folder.name, name=name, size=size, status='queued',
                                  created=time.time(), frame=None, error='', **source))
        save()


@app.post('/api/local-projects')
@auth
def local_project():
    raw = request.get_json().get('path')
    if not isinstance(raw, str):
        abort(400, 'Enter the absolute path on the render PC.')
    path = Path(raw.strip().strip('"'))
    if not path.is_absolute() or path.suffix.lower() != '.blend':
        abort(400, 'Enter the absolute path of a .blend file on the render PC.')
    if not path.is_file():
        abort(400, 'The render PC cannot find that .blend file.')
    folder = DATA / uuid.uuid4().hex
    folder.mkdir()
    enqueue_project(folder, path.name, path.stat().st_size, local_project=str(path))
    return jsonify(ok=True)


def import_zip(folder, part):
    try:
        project = project_bundle.unpack(part, folder / 'source')
        part.unlink()
        enqueue_project(folder, project.name, project.stat().st_size,
                        bundled_project=project.relative_to(folder).as_posix())
    except Exception as exc:
        (folder / 'import-error.txt').write_text(str(exc) or 'Could not open ZIP.')
    finally:
        with lock:
            importing_ids.discard(folder.name)


@app.get('/api/uploads/<ident>/status')
@auth
def upload_status(ident):
    folder = folder_for(ident)
    with lock:
        if any(j['id'] == ident for j in state['jobs']):
            return jsonify(ready=True)
        error = folder / 'import-error.txt'
        if error.exists():
            abort(400, error.read_text())
        if ident not in importing_ids:
            abort(409, 'Import interrupted. Upload the project ZIP again.')
    return jsonify(ready=False)


@app.post('/api/uploads/<ident>/finish')
@auth
def upload_finish(ident):
    folder = folder_for(ident)
    with lock:
        meta = json.loads((folder / 'upload.json').read_text())
        part = folder / 'project.part'
        if not part.exists() or part.stat().st_size != meta['size']:
            abort(400, 'Incomplete upload.')
        if meta['name'].lower().endswith('.zip'):
            if (folder / 'importing').exists():
                abort(409, 'ZIP import already started.')
            (folder / 'importing').touch()
            importing_ids.add(ident)
            threading.Thread(target=import_zip, args=(folder, part), daemon=True).start()
            return jsonify(importing=True), 202
        part.rename(folder / 'project.blend')
        enqueue_project(folder, meta['name'], meta['size'])
    return jsonify(ok=True)

@app.post('/api/queue')
@auth
def queue_control():
    global run_started, run_frames, run_finished
    with lock:
        if request.get_json()['paused']:
            pause_queue()
        else:
            if any(j['status'] == 'stopping' for j in state['jobs']):
                abort(409, 'Wait for the current frame to finish saving.')
            for job in state['jobs']:
                if job['status'] == 'stopped' and not job.get('hidden'):
                    job.update(status='queued', error='', hidden=False)
            if state['paused']:
                run_started, run_frames, run_finished = time.monotonic(), 0, None
            state['paused'] = False
        save()
    return jsonify(ok=True)

def pause_queue():
    global run_finished
    if not active_ids and run_started and run_finished is None:
        run_finished = time.monotonic()
    state['paused'] = True
    for job in state['jobs']:
        if job['id'] in active_ids and job['status'] in ('rendering', 'encoding'):
            job['status'] = 'stopping'
            (DATA / job['id'] / 'stop.request').touch()


@app.post('/api/queue/parallel')
@auth
def parallel_limit():
    limit = request.get_json().get('limit')
    if type(limit) is not int or not 1 <= limit <= 16:
        abort(400, 'Choose between 1 and 16 simultaneous projects.')
    with lock:
        state['parallel_jobs'] = limit
        save()
    return jsonify(ok=True)


@app.get('/api/usage')
@auth
def usage():
    return jsonify(hardware.snapshot)


@app.post('/api/queue/clear')
@auth
def clear_queue():
    with lock:
        for job in list(state['jobs']):
            if job['status'] == 'completed' and job['id'] not in active_ids:
                delete_job(job)
        save()
    return jsonify(ok=True)

def remove_job(job):
    job['hidden'] = True
    job['updated'] = time.time()
    if job['id'] in active_ids and job['status'] != 'finalizing':
        job['status'] = 'stopping'
        (DATA / job['id'] / 'stop.request').touch()
    elif job['status'] == 'queued':
        job['status'] = 'removed'

def delete_job(job):
    if not re.fullmatch('[a-f0-9]{32}', job['id']):
        abort(400, 'Invalid job ID.')
    job.update(delete_requested=True, hidden=True, updated=time.time())
    if job['id'] in active_ids:
        if job['status'] != 'finalizing':
            job['status'] = 'stopping'
            (DATA / job['id'] / 'stop.request').touch()
        return
    try:
        recovery.safe_remove(DATA, job['id'])
        state['jobs'] = [j for j in state['jobs'] if j['id'] != job['id']]
    except OSError:
        job.update(status='delete_pending', error='Waiting for open files to close before deletion.')


def validate_settings(body):
    if not isinstance(body, dict):
        abort(400, 'Settings must be an object.')
    limits = {'resolution_x': (4, 16384), 'resolution_y': (4, 16384), 'resolution_percentage': (1, 100),
              'samples': (1, 1048576), 'fps': (1, 240)}
    clean = {}
    for key, value in body.items():
        if value is None or value == '':
            continue
        if key == 'keep_frames':
            if not isinstance(value, bool):
                abort(400, 'Keep frames must be yes or no.')
            clean[key] = value
            continue
        if key.startswith(('video_', 'frame_')):
            spec = encoding_schema().get(key)
            if not spec:
                abort(400, 'Unknown encoding setting.')
            kind = spec['type']
            if kind == 'ENUM':
                if value not in [c[0] for c in spec['choices']] or (key == 'video_codec' and value == 'NONE'):
                    abort(400, 'Unsupported encoding option.')
            elif kind == 'BOOLEAN':
                if not isinstance(value, bool):
                    abort(400, 'Expected yes or no.')
            else:
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not max(0, spec['min']) <= value <= spec['max'] or (kind == 'INT' and int(value) != value):
                    abort(400, 'Encoding setting outside supported range.')
            clean[key] = value
            continue
        if key not in limits:
            abort(400, 'Unknown render setting.')
        try:
            number = float(value)
        except (TypeError, ValueError):
            abort(400, 'Invalid render setting.')
        low, high = limits[key]
        if not math.isfinite(number) or not low <= number <= high or (key != 'fps' and not number.is_integer()):
            abort(400, 'Render setting outside supported range.')
        clean[key] = number if key == 'fps' else int(number)
    return clean

@app.post('/api/settings')
@auth
def global_settings():
    body = request.get_json()
    if not isinstance(body, dict):
        abort(400)
    body = dict(body)
    retention = body.pop('cleanup', state['cleanup'])
    if not isinstance(retention, dict) or set(retention) != set(cleanup.DEFAULTS) or any(
        isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 3650 for v in retention.values()):
        abort(400, 'Cleanup days must be integers from 0 (disabled) to 3650.')
    threshold = body.pop('zip_threshold', state['zip_threshold'])
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not math.isfinite(threshold) or int(threshold) != threshold or not 1 <= threshold <= 1000:
        abort(400, 'ZIP threshold must be between 1 and 1000 files.')
    clean = validate_settings(body)
    with lock:
        state['global_settings'] = clean
        state['zip_threshold'] = int(threshold)
        state['cleanup'] = retention
        save()
    return jsonify(ok=True)

def effective_settings(job):
    return {**state['global_settings'], **job.get('settings', {})}

def frame_settings(options):
    return {k: v for k, v in options.items() if not k.startswith('video_') and k != 'keep_frames'}

def prepare_settings(job, folder):
    effective = effective_settings(job)
    snapshot = folder / 'render-settings.json'
    previous = json.loads(snapshot.read_text()) if snapshot.exists() else job.get('settings', {})
    if frame_settings(previous) != frame_settings(effective) and (folder / 'checkpoint.json').exists():
        recovery.discard(folder)
        (folder / 'full-render.request').unlink(missing_ok=True)
        job.update(frame=None, fallback=False, error='Effective settings changed. Starting from scratch.')
    snapshot.write_text(json.dumps(effective))
    return effective

@app.post('/api/jobs/<ident>/settings')
@auth
def job_settings(ident):
    clean = validate_settings(request.get_json())
    with lock:
        job = next((j for j in state['jobs'] if j['id'] == ident and not j.get('hidden')), None)
        if not job:
            abort(404)
        if job['status'] in ('rendering', 'stopping', 'encoding') or ident in active_ids:
            abort(409, 'Stop the render before editing settings.')
        folder = DATA / ident
        if job.get('source_removed'):
            abort(409, 'The source file expired. Upload the project again to render it.')
        if clean != job.get('settings', {}):
            if frame_settings(clean) != frame_settings(job.get('settings', {})):
                recovery.discard(folder)
            (folder / 'full-render.request').unlink(missing_ok=True)
            (folder / 'settings.json').write_text(json.dumps(clean))
            job.update(settings=clean, updated=time.time())
            if job['status'] == 'completed':
                job['status'] = 'stopped'
            job['error'] = 'Settings saved. Image changes restart frames; video changes reuse saved frames.'
        save()
    return jsonify(ok=True)

@app.get('/api/download-all')
@auth
def download_all():
    with lock:
        jobs = [(j['id'], j['name']) for j in state['jobs'] if j['status'] == 'completed']
    if not jobs:
        abort(404, 'No completed videos yet.')
    if len(jobs) < state['zip_threshold']:
        return redirect('/static/downloads.html')
    archive = tempfile.TemporaryFile(dir=DATA)
    try:
        with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_STORED, allowZip64=True) as bundle:
            for ident, name in jobs:
                path = recovery.output_path(DATA / ident)
                safe = re.sub(r'[^\w .()-]', '_', Path(name.replace('\\', '/')).stem)[:120]
                if path.exists():
                    bundle.write(path, f'{safe}-{ident[:8]}{path.suffix}')
        size = archive.tell()
        archive.seek(0)
        response = send_file(archive, mimetype='application/zip', as_attachment=True, download_name='render-desk-videos.zip')
        response.content_length = size
        response.call_on_close(archive.close)
        return response
    except Exception:
        archive.close()
        raise

@app.get('/api/downloads')
@auth
def downloads():
    with lock:
        return jsonify(files=[{'name': Path(j['name']).stem + recovery.output_path(DATA / j['id']).suffix, 'url': f"/api/jobs/{j['id']}/video?download=1"} for j in state['jobs'] if j['status'] == 'completed'])

@app.post('/api/queue/order')
@auth
def reorder_queue():
    with lock:
        ids = request.get_json().get('ids', [])
        queued = {j['id']: j for j in state['jobs'] if j['status'] == 'queued'}
        if len(ids) != len(queued) or set(ids) != set(queued):
            abort(409, 'Queue changed. Refresh and try again.')
        state['jobs'] = [j for j in state['jobs'] if j['status'] != 'queued'] + [queued[i] for i in ids]
        save()
    return jsonify(ok=True)

@app.post('/api/jobs/<ident>/<action>')
@auth
def control(ident, action):
    with lock:
        job = next((j for j in state['jobs'] if j['id'] == ident), None)
        if not job:
            abort(404)
        if action == 'delete':
            delete_job(job)
        elif action == 'remove':
            remove_job(job)
        elif action in ('stop', 'cancel') and job['status'] in ('queued', 'rendering', 'encoding'):
            pause_queue()
            if ident not in active_ids:
                job['status'] = 'stopped'
        elif action in ('retry', 'resume', 'restart') and job['status'] in ('failed', 'cancelled', 'stopped', 'removed') and ident not in active_ids:
            if action == 'restart':
                recovery.discard(DATA / ident)
                job['frame'] = None
            job.update(status='queued', error='', hidden=False)
        else:
            abort(409)
        job['updated'] = time.time()
        save()
    return jsonify(ok=True)

@app.get('/api/jobs/<ident>/log')
@auth
def log(ident):
    path = folder_for(ident) / 'render.log'
    if not path.exists():
        return jsonify(text='Waiting to render…')
    with path.open('rb') as file:
        file.seek(max(0, path.stat().st_size - 24000))
        return jsonify(text=file.read().decode('utf-8', errors='replace'))

@app.get('/api/jobs/<ident>/video')
@auth
def video(ident):
    with lock:
        job = next((j for j in state['jobs'] if j['id'] == ident and j['status'] == 'completed'), None)
        if not job:
            abort(404)
        path = recovery.output_path(folder_for(ident))
    return send_file(path, conditional=True, as_attachment=request.args.get('download') == '1',
                     download_name=Path(job['name']).stem + path.suffix)

@app.get('/api/jobs/<ident>/still')
@auth
def last_frame(ident):
    folder = folder_for(ident)
    with lock:
        if not any(j['id'] == ident and j['status'] == 'stopped' for j in state['jobs']):
            abort(404)
        checkpoint = folder / 'checkpoint.json'
        frames = json.loads(checkpoint.read_text()).get('frames', []) if checkpoint.exists() else []
        if not frames:
            abort(404)
        name = frames[-1]['file']
        if not re.fullmatch(r'frame-[0-9]+[.][a-zA-Z0-9]+', name):
            abort(404)
        path = folder / 'frames' / name
        if not path.is_file() or path.resolve().parent != folder.resolve() / 'frames':
            abort(404)
        if path.suffix.lower() in ('.png', '.jpg', '.jpeg', '.webp'):
            return send_file(path, conditional=True)
    result = subprocess.run([recovery.tool('ffmpeg'), '-v', 'error', '-i', str(path),
        '-frames:v', '1', '-f', 'image2pipe', '-vcodec', 'png', '-'], capture_output=True)
    if result.returncode:
        abort(422, 'Unable to display this frame format.')
    return send_file(io.BytesIO(result.stdout), mimetype='image/png')


@app.get('/api/jobs/<ident>/frames')
@auth
def frame_archive(ident):
    path = folder_for(ident) / 'frames.zip'
    if not path.exists():
        abort(404)
    return send_file(path, as_attachment=True, download_name=f'frames-{ident[:8]}.zip', conditional=True)

def worker():
    next_cleanup = time.time() + 3600
    with lock:
        for pending in list(state['jobs']):
            if pending.get('delete_requested'):
                delete_job(pending)
        save()
    while True:
        with lock:
            if time.time() >= next_cleanup:
                try:
                    cleanup.collect(DATA, state, active_ids | importing_ids)
                    save()
                except Exception as exc:
                    print('Cleanup deferred: ' + str(exc), flush=True)
                next_cleanup = time.time() + 3600
            if not state['paused']:
                dispatch_jobs()
        time.sleep(.25)


def dispatch_jobs():
    # Called with lock held. Reserve each slot before starting its thread.
    for job in state['jobs']:
        if len(active_ids) >= state['parallel_jobs']:
            break
        if job['status'] != 'queued' or job['id'] in active_ids:
            continue
        job.update(status='rendering', started=time.time(), error='', frame_seconds=None)
        job.pop('frame_finished_at', None)
        job['recent_frame_times'] = []
        active_ids.add(job['id'])
        threading.Thread(target=run_job, args=(job,), daemon=True).start()
        save()


def run_job(job):
    global run_frames, run_finished
    folder = DATA / job['id']
    try:
        with lock:
            effective_settings_snapshot = prepare_settings(job, folder)
        project = Path(job['local_project']) if job.get('local_project') else folder / job.get('bundled_project', 'project.blend')
        if not project.is_file() and ('local_project' in job or 'bundled_project' in job):
            raise RuntimeError('Project file is missing or inaccessible: ' + str(project))
        blender = blender_path()
        if not blender:
            raise RuntimeError('Blender not found. Set BLENDER_PATH in start.ps1.')
        if not recovery.tool('ffmpeg') or not recovery.tool('ffprobe'):
            raise RuntimeError('Install FFmpeg and FFprobe or set FFMPEG_PATH and FFPROBE_PATH.')
        (folder / 'stop.request').unlink(missing_ok=True)
        try:
            plan = recovery.validate(folder)
            if plan and plan.get('version') != 2:
                raise RuntimeError('Switching legacy video checkpoints to image frames.')
        except Exception as exc:
            recovery.discard(folder)
            job['error'] = 'Checkpoint unusable; restarting from scratch: ' + str(exc)
        cache = DATA / 'optix-cache'
        cache.mkdir(exist_ok=True)
        env = dict(os.environ, OPTIX_CACHE_PATH=str(cache.resolve()))
        with lock:
            if job['status'] in ('stopped', 'stopping'):
                job['status'] = 'stopped'
                return
            process = subprocess.Popen([blender, '--background', '--disable-autoexec', str(project),
                '--python-exit-code', '1', '--python', str(ROOT / 'render.py'), '--', str(folder)],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        with (folder / 'render.log').open('ab') as logfile:
            for line in process.stdout:
                logfile.write(line)
                logfile.flush()
                text = line.decode('utf-8', errors='replace')
                range_match = re.search(r'CLOUD_RANGE:(-?\d+):(-?\d+):(\d+)', text)
                if range_match:
                    with lock:
                        job['start'], job['end'], job['step'] = map(int, range_match.groups())
                        save()
                match = re.search(r'CLOUD_FRAME:(-?\d+):(-?\d+):(-?\d+)', text)
                if match:
                    with lock:
                        run_frames += 1
                        duration = re.search(r' seconds=([0-9.]+)', text)
                        if duration:
                            job['frame_seconds'] = float(duration[1])
                            job['recent_frame_times'] = (job.get('recent_frame_times', []) + [job['frame_seconds']])[-10:]
                            job['frame_finished_at'] = time.time()
                        job['frame'], job['start'], job['end'] = map(int, match.groups())
                        save()
        code = process.wait()
        with lock:
            should_encode = code == 0 and job['status'] != 'stopping'
            if should_encode:
                job['status'] = 'encoding'
                save()
        if should_encode:
            output = recovery.encode(folder, blender)
            with lock:
                finalize = job['status'] != 'stopping'
                if finalize:
                    job['status'] = 'finalizing'
                    save()
            if finalize:
                recovery.finish_frames(folder, effective_settings_snapshot.get('keep_frames', False))
        with lock:
            if job['status'] == 'stopping':
                job['status'] = 'stopped'
            else:
                if code != 0:
                    raise RuntimeError(f'Blender exited with code {code}. Check the render log.')
                state['file_completions'] += 1
                job.update(status='completed', finished=time.time(), updated=time.time())
    except Exception as exc:
        with lock:
            if job['status'] == 'stopping':
                job['status'] = 'stopped'
            elif job['status'] != 'stopped':
                job.update(status='failed', error=str(exc))
    finally:
        with lock:
            job['updated'] = time.time()
            active_ids.discard(job['id'])
            if not active_ids and state['paused']:
                run_finished = time.monotonic()
            if job.get('delete_requested'):
                delete_job(job)
            if not active_ids and not any(j['status'] == 'queued' for j in state['jobs']):
                if not state['paused'] and job['status'] in ('completed', 'failed'):
                    state['queue_completions'] += 1
                    run_finished = time.monotonic()
                state['paused'] = True
            save()

if __name__ == '__main__':
    from waitress import serve
    threading.Thread(target=hardware.monitor, args=(DATA,), daemon=True).start()
    threading.Thread(target=worker, daemon=True).start()
    print(f'Render desk: http://127.0.0.1:{os.environ.get("PORT", 7860)}', flush=True)
    print('Login password: ' + config['password'], flush=True)
    serve(app, host='0.0.0.0', port=int(os.environ.get('PORT', 7860)), threads=8, max_request_body_size=9 * 1024**2)
