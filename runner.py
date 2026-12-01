"""
Nodify Agents Flow — sequential pipeline runner.
"""
import json
import os
import re
import threading
import time
import traceback
import uuid
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
load_dotenv()

from flask import Flask, jsonify, render_template, request
from werkzeug.middleware.proxy_fix import ProxyFix

import llm
import store
from nodify import NodifyClient
from sandbox import exec_before, exec_after


app = Flask(__name__, template_folder='templates')
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1, x_prefix=1)

NODIFY_API_URL = os.environ.get('NODIFY_API_URL', '')
if not NODIFY_API_URL:
    raise SystemExit("NODIFY_API_URL is not set.")

SYNC_INTERVAL = int(os.environ.get('SYNC_INTERVAL_SECONDS', '600'))

nodify = NodifyClient(NODIFY_API_URL)
store.init()

_jobs = {}
_jobs_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------
def now_iso():
    return datetime.now(timezone.utc).isoformat()


def sanitize_key_part(s):
    return re.sub(r'[^a-zA-Z0-9_-]', '_', s or 'unnamed')


def parse_pipeline_config(payload):
    if payload is None:
        raise ValueError("content has no payload")
    config = payload if isinstance(payload, dict) else json.loads(payload)
    steps = config.get('steps')
    if not isinstance(steps, list) or not steps:
        raise ValueError("config.steps must be a non-empty list")
    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            raise ValueError(f"steps[{i}] must be an object")
        if not step.get('name'):
            raise ValueError(f"steps[{i}].name is required")
    llm_cfg = config.get('llm')
    if llm_cfg is not None and not isinstance(llm_cfg, dict):
        raise ValueError("config.llm must be an object when provided")
    return config


PLACEHOLDER_RE = re.compile(r'\{\{\s*state\.([a-zA-Z0-9_.]+)\s*\}\}')

def render_context(template, state):
    def repl(match):
        path = match.group(1).split('.')
        value = state
        for part in path:
            if isinstance(value, dict):
                value = value.get(part, '')
            else:
                return ''
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False)
        return str(value)
    return PLACEHOLDER_RE.sub(repl, template)


# ---------------------------------------------------------------------------
# Run-summary helpers
# ---------------------------------------------------------------------------
def _parse_summary_value(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except Exception:
            return {}
    return {}


def _normalize_run_summary(data):
    summary = _parse_summary_value(data.get('value'))
    started = summary.get('creationDate')
    duration = summary.get('durationSeconds') or 0
    finished = None
    if started and duration:
        try:
            dt = datetime.fromisoformat(started.replace('Z', '+00:00'))
            finished = (dt + timedelta(seconds=float(duration))).isoformat()
        except Exception:
            finished = None

    status = summary.get('status') or 'unknown'
    ui_status = 'done' if status == 'success' else status

    return {
        'job_id': data.get('key') or data.get('id'),
        'content_code': data.get('content_code'),
        'description': data.get('name') or data.get('key'),
        'status': ui_status,
        'started': started,
        'finished': finished,
        'duration': duration,
        'error': summary.get('error'),
        'steps': summary.get('steps') or [],
    }


def _job_to_run(job):
    """Shape an in-memory job like a normalized run summary."""
    return {
        'job_id': job['job_id'],
        'content_code': job['content_code'],
        'description': job['description'],
        'status': job['status'],   # running | done | failed
        'started': job['started'],
        'finished': job['finished'],
        'duration': None,
        'error': job.get('error'),
        'steps': [
            {
                'name': s['name'],
                'status': s['status'],
                'duration': s['duration'],
                'message': s['message'],
                'prompt': s.get('prompt'),
                'output': s.get('output'),
                'error': s.get('error'),
            }
            for s in job['steps']
        ],
    }


def _compute_run_stats(content_code):
    datas = store.get_datas_for_content(content_code)
    success = failure = 0
    last_run_at = None
    last_run_status = None
    for d in datas:
        if not (d.get('key') or '').startswith('run_summary_'):
            continue
        summary = _parse_summary_value(d.get('value'))
        status = summary.get('status')
        if status == 'success':
            success += 1
        elif status == 'failed':
            failure += 1
        started = summary.get('creationDate')
        if started and (last_run_at is None or started > last_run_at):
            last_run_at = started
            last_run_status = 'done' if status == 'success' else status
    return {
        'success_count': success,
        'failure_count': failure,
        'last_run_at': last_run_at,
        'last_run_status': last_run_status,
    }


# ---------------------------------------------------------------------------
# Sync (REST — Nodify is the single source of truth)
# ---------------------------------------------------------------------------
def sync_one(content_code):
    try:
        content = nodify.get_content_by_code(content_code)
        if not content:
            store.set_sync_error(content_code, "content not found")
            return False

        config = parse_pipeline_config(content.get('payload'))
        description = ((content.get('description') or '').strip()
                       or config.get('name') or content_code)
        name = config.get('name') or description
        store.upsert_config(content_code, description, name, config)

        try:
            datas = nodify.get_datas_by_content(content_code)
        except Exception as e:
            store.set_sync_error(content_code, f"get datas failed: {e}")
            return False

        store.upsert_data_entries(content_code, datas)
        store.set_sync_error(content_code, None)
        print(f"[sync] {content_code}: OK, {len(datas)} datas", flush=True)
        return True
    except Exception as e:
        print(f"[sync] exception for {content_code}: {e}", flush=True)
        store.set_sync_error(content_code, str(e))
        return False


def sync_all():
    codes = store.list_config_codes()
    ok = err = 0
    for code in codes:
        if sync_one(code):
            ok += 1
        else:
            err += 1
    return ok, err


def background_sync_loop():
    while True:
        try:
            time.sleep(SYNC_INTERVAL)
            print("[sync] background sync starting", flush=True)
            ok, err = sync_all()
            print(f"[sync] done: {ok} ok, {err} errors", flush=True)
        except Exception as e:
            print(f"[sync] error: {e}", flush=True)


# ---------------------------------------------------------------------------
# Pipeline execution
# ---------------------------------------------------------------------------
def run_pipeline(job_id):
    with _jobs_lock:
        job = _jobs.get(job_id)
    if not job:
        return

    config = job['config']
    steps_cfg = config['steps']
    llm_cfg = job.get('llm_cfg') or {}
    llm_timeout = job.get('llm_timeout') or llm_cfg.get('timeout')
    state = dict(job['initial_state'] or {})
    steps_state = job['steps']
    start_time = time.time()

    try:
        for step_cfg, step_state in zip(steps_cfg, steps_state):
            step_start = time.time()
            step_state['status'] = 'running'
            step_state['message'] = 'Running step'
            step_state['prompt'] = None
            step_state['output'] = None
            step_state['error'] = None

            try:
                safe_name = sanitize_key_part(step_cfg['name'])

                if step_cfg.get('script_before'):
                    state = exec_before(
                        step_cfg['script_before'], state, llm_cfg,
                    )

                prompt = render_context(step_cfg.get('context', ''), state)
                step_state['prompt'] = prompt
                if prompt.strip():
                    output = llm.chat(prompt, llm_cfg, timeout=llm_timeout)
                else:
                    output = ""
                step_state['output'] = output

                if step_cfg.get('script_after'):
                    state = exec_after(
                        step_cfg['script_after'], state, output, llm_cfg,
                    )
                else:
                    state[f'output_{safe_name}'] = output

                step_state['status'] = 'done'
                step_state['duration'] = round(time.time() - step_start, 2)
                step_state['message'] = 'Success'
            except Exception as e:
                step_state['status'] = 'failed'
                step_state['duration'] = round(time.time() - step_start, 2)
                step_state['message'] = f"Failed: {str(e)}"
                step_state['error'] = str(e)
                raise

        total = round(time.time() - start_time, 2)
        with _jobs_lock:
            job['status'] = 'done'
            job['finished'] = now_iso()
            job['result'] = state

        _publish_summary(job, steps_state, total, status='success')

    except Exception as e:
        total = round(time.time() - start_time, 2)
        error_msg = f"Run failed: {str(e)}"
        print(f"[run] {job_id}: failed — {traceback.format_exc()}", flush=True)
        with _jobs_lock:
            job['status'] = 'failed'
            job['finished'] = now_iso()
            job['error'] = error_msg
            job['result'] = state
        _publish_summary(job, steps_state, total, status='failed', error=error_msg)


def _publish_summary(job, steps_state, duration, status, error=None):
    summary = {
        "status": status,
        "creationDate": job['started'],
        "durationSeconds": duration,
        "steps": [
            {
                "name": s["name"],
                "status": s["status"],
                "duration": s["duration"],
                "message": s["message"],
                "prompt": s.get("prompt"),
                "output": s.get("output"),
                "error": s.get("error"),
            }
            for s in steps_state
        ],
    }
    if error:
        summary["error"] = error

    key = f"run_summary_{job['job_id'][:8]}"
    try:
        ok = nodify.save_data(job['content_code'], key, summary,
                              name=f"Run {job['job_id'][:8]} Summary",
                              data_type="json")
        if ok:
            sync_one(job['content_code'])
    except Exception as err:
        print(f"[nodify] Error saving summary: {err}", flush=True)


def start_job(content_code, cfg):
    job_id = str(uuid.uuid4())
    initial_state = dict(cfg['config'].get('initial_state') or {})
    llm_cfg = llm.resolve_config(cfg['config'].get('llm'))
    llm_timeout = llm_cfg.get('timeout')
    with _jobs_lock:
        _jobs[job_id] = {
            'job_id': job_id,
            'content_code': content_code,
            'description': cfg['description'],
            'status': 'running',
            'started': now_iso(),
            'finished': None,
            'error': None,
            'config': cfg['config'],
            'llm_cfg': llm_cfg,
            'llm_timeout': llm_timeout,
            'initial_state': initial_state,
            'steps': [
                {
                    'name': s['name'],
                    'status': 'pending',
                    'duration': 0,
                    'message': 'Pending',
                    'prompt': None,
                    'output': None,
                    'error': None,
                }
                for s in cfg['config']['steps']
            ],
            'result': None,
        }
    if app.config.get('SYNC_RUN'):
        run_pipeline(job_id)
    else:
        threading.Thread(target=run_pipeline, args=(job_id,), daemon=True).start()
    return job_id


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.route('/')
def index():
    # The global header no longer shows provider/model — those are
    # per-config. Only the sync interval stays global.
    return render_template(
        'index.html',
        sync_interval=SYNC_INTERVAL,
    )


@app.route('/api/configs', methods=['GET'])
def api_list_configs():
    codes = store.list_config_codes()
    if codes and not store.list_configs():
        for code in codes:
            sync_one(code)

    configs = store.list_configs()
    for c in configs:
        c.update(_compute_run_stats(c['content_code']))
        c['datas_count'] = store.count_datas(c['content_code'])
    configs.sort(key=lambda c: c.get('last_run_at') or c.get('last_synced') or '',
                 reverse=True)
    return jsonify({'configs': configs})


@app.route('/api/configs', methods=['POST'])
def api_create_config():
    data = request.get_json(silent=True) or {}
    code = (data.get('code') or '').strip()
    if not code:
        return jsonify({'error': 'code is required'}), 400
    if not sync_one(code):
        cfg = store.get_config(code)
        err = cfg.get('last_sync_error') if cfg else 'sync failed'
        return jsonify({'error': err}), 400
    cfg = store.get_config(code)
    cfg.update(_compute_run_stats(code))
    return jsonify(cfg), 201


@app.route('/api/configs/<content_code>', methods=['GET'])
def api_get_config(content_code):
    sync_one(content_code)
    cfg = store.get_config(content_code)
    if not cfg:
        return jsonify({'error': 'not found'}), 404
    cfg.update(_compute_run_stats(content_code))
    # Expose the resolved LLM config for display in the config view.
    cfg['llm'] = llm.resolve_config((cfg.get('config') or {}).get('llm'))
    cfg['datas'] = store.get_datas_for_content(content_code)
    return jsonify(cfg)


@app.route('/api/configs/<content_code>', methods=['DELETE'])
def api_delete_config(content_code):
    store.delete_config(content_code)
    return jsonify({'status': 'ok'})


@app.route('/api/configs/<content_code>/sync', methods=['POST'])
def api_sync_config(content_code):
    if not sync_one(content_code):
        cfg = store.get_config(content_code)
        err = cfg.get('last_sync_error') if cfg else 'sync failed'
        return jsonify({'error': err}), 400
    cfg = store.get_config(content_code)
    cfg.update(_compute_run_stats(content_code))
    cfg['llm'] = llm.resolve_config((cfg.get('config') or {}).get('llm'))
    return jsonify(cfg)


@app.route('/api/configs/<content_code>/run', methods=['POST'])
def api_run_config(content_code):
    cfg = store.get_config(content_code)
    if not cfg or not cfg.get('config'):
        return jsonify({'error': 'config not found; sync it first'}), 404
    job_id = start_job(content_code, cfg)
    return jsonify({'job_id': job_id}), 202


@app.route('/api/configs/<content_code>/datas', methods=['GET'])
def api_get_config_datas(content_code):
    sync_one(content_code)
    return jsonify({'datas': store.get_datas_for_content(content_code)}), 200


@app.route('/api/configs/<content_code>/runs', methods=['GET'])
def api_config_runs(content_code):
    sync_one(content_code)
    datas = store.get_datas_for_content(content_code)
    persisted = [_normalize_run_summary(d) for d in datas
                 if (d.get('key') or '').startswith('run_summary_')]

    # A persisted summary has job_id == 'run_summary_<uuid[:8]>'.
    # Live jobs have job_id == '<uuid>' (full). Dedupe on the 8-char
    # prefix so a live job that already published its summary is not
    # counted twice.
    persisted_prefixes = set()
    for r in persisted:
        jid = r.get('job_id') or ''
        prefix = jid[len('run_summary_'):] if jid.startswith('run_summary_') else jid[:8]
        persisted_prefixes.add(prefix)

    with _jobs_lock:
        live = [
            _job_to_run(j) for j in _jobs.values()
            if j.get('content_code') == content_code
            and j['job_id'][:8] not in persisted_prefixes
        ]

    runs = live + persisted
    runs.sort(key=lambda r: r.get('started') or '', reverse=True)
    return jsonify({'runs': runs})

@app.route('/api/sync-all', methods=['POST'])
def api_sync_all():
    ok, err = sync_all()
    return jsonify({'ok': ok, 'errors': err})


@app.route('/api/jobs/<job_id>', methods=['GET'])
def api_get_job(job_id):
    with _jobs_lock:
        job = _jobs.get(job_id)
    if job:
        return jsonify(job)
    data = store.find_data_by_key(job_id)
    if not data and not store.list_configs():
        for code in store.list_config_codes():
            sync_one(code)
        data = store.find_data_by_key(job_id)
    if not data:
        return jsonify({'error': 'not found'}), 404
    return jsonify(_normalize_run_summary(data))


@app.route('/api/jobs/<job_id>', methods=['DELETE'])
def api_delete_job(job_id):
    with _jobs_lock:
        _jobs.pop(job_id, None)
    return jsonify({'status': 'ok'})


@app.route('/api/health', methods=['GET'])
def api_health():
    return jsonify({
        'status': 'ok',
        'default_provider': llm.default_provider(),
        'default_model': llm.default_model(),
    })


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------
if __name__ == '__main__':
    port = int(os.environ.get('RUNNER_PORT', '5000'))
    print(f"[startup] REGISTRY_PATH = {os.path.abspath(store.REGISTRY_PATH)}", flush=True)
    print(f"[startup] NODIFY_API_URL = {NODIFY_API_URL}", flush=True)
    print(f"[startup] default LLM = {llm.default_provider()} / {llm.default_model()}", flush=True)

    def _startup_sync():
        print("[sync] startup sync starting", flush=True)
        print(f"[sync] startup done: {sync_all()}", flush=True)

    threading.Thread(target=_startup_sync, daemon=True).start()
    threading.Thread(target=background_sync_loop, daemon=True).start()
    app.run(host='0.0.0.0', port=port)