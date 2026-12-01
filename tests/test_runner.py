import json

import pytest

import llm
import runner


def _payload(config):
    return json.dumps(config)


# ---------------------------------------------------------------------------
# render_context
# ---------------------------------------------------------------------------
def test_render_context_replaces_state_values():
    assert runner.render_context("Hello {{state.name}}", {'name': 'Bob'}) == "Hello Bob"


def test_render_context_handles_missing_keys():
    assert runner.render_context("Hello {{state.nope}}", {}) == "Hello "


def test_render_context_serializes_dicts():
    out = runner.render_context("{{state.data}}", {'data': {'a': 1}})
    assert '"a": 1' in out


# ---------------------------------------------------------------------------
# parse_pipeline_config
# ---------------------------------------------------------------------------
def test_parse_pipeline_config_from_json_string():
    payload = _payload({'steps': [{'name': 'hello', 'context': 'Say hi'}]})
    assert runner.parse_pipeline_config(payload)['steps'][0]['name'] == 'hello'


def test_parse_pipeline_config_from_dict():
    payload = {'steps': [{'name': 'hello', 'context': 'Say hi'}]}
    assert runner.parse_pipeline_config(payload) == payload


def test_parse_pipeline_config_empty_raises():
    with pytest.raises(ValueError):
        runner.parse_pipeline_config(None)


def test_parse_pipeline_config_no_steps_raises():
    with pytest.raises(ValueError, match="steps"):
        runner.parse_pipeline_config({'name': 'x'})


def test_parse_pipeline_config_accepts_optional_llm_block():
    cfg = runner.parse_pipeline_config({
        'steps': [{'name': 'a'}],
        'llm': {'provider': 'ollama', 'model': 'nodify-ai'},
    })
    assert cfg['llm']['provider'] == 'ollama'


def test_parse_pipeline_config_rejects_non_object_llm():
    with pytest.raises(ValueError, match="config.llm"):
        runner.parse_pipeline_config({
            'steps': [{'name': 'a'}],
            'llm': 'not-an-object',
        })


# ---------------------------------------------------------------------------
# llm.resolve_config
# ---------------------------------------------------------------------------
def test_resolve_config_uses_env_defaults_when_block_missing():
    cfg = llm.resolve_config(None)
    assert cfg['provider'] in {'ollama', 'openai', 'deepseek', 'gemini'}
    assert cfg['model']
    assert cfg['timeout'] > 0
    assert cfg['options'] == {}


def test_resolve_config_merges_workflow_block():
    cfg = llm.resolve_config({
        'provider': 'ollama',
        'model': 'nodify-ai',
        'host': 'https://ollama.azirar.ovh',
        'timeout': 720,
        'options': {'temperature': 0.2, 'num_predict': 512},
    })
    assert cfg['provider'] == 'ollama'
    assert cfg['model'] == 'nodify-ai'
    assert cfg['host'] == 'https://ollama.azirar.ovh'
    assert cfg['timeout'] == 720
    assert cfg['options'] == {'temperature': 0.2, 'num_predict': 512}


def test_resolve_config_coerces_bad_timeout():
    cfg = llm.resolve_config({'provider': 'ollama', 'timeout': 'not-a-number'})
    # Falls back to the env default instead of crashing.
    assert isinstance(cfg['timeout'], int)
    assert cfg['timeout'] > 0


def test_resolve_config_unknown_provider_keeps_defaults():
    cfg = llm.resolve_config({'provider': ''})
    # Empty string falls back to env provider.
    assert cfg['provider'] == llm.default_provider()


# ---------------------------------------------------------------------------
# API: configs
# ---------------------------------------------------------------------------
def test_create_config_syncs_and_stores_description(client, fake_nodify):
    fake_nodify.set_content(
        'JSON-DEV-1',
        _payload({'name': 'p1', 'steps': [{'name': 'a', 'context': 'x'}]}),
        description='My Pipeline',
    )
    r = client.post('/api/configs', json={'code': 'JSON-DEV-1'})
    assert r.status_code == 201
    data = r.get_json()
    assert data['description'] == 'My Pipeline'
    assert data['content_code'] == 'JSON-DEV-1'


def test_create_config_unknown_content_returns_400(client):
    r = client.post('/api/configs', json={'code': 'MISSING'})
    assert r.status_code == 400


def test_list_configs(client, fake_nodify):
    fake_nodify.set_content('JSON-DEV-1',
        _payload({'steps': [{'name': 'a', 'context': 'x'}]}), description='P1')
    fake_nodify.set_content('JSON-DEV-2',
        _payload({'steps': [{'name': 'b', 'context': 'y'}]}), description='P2')
    client.post('/api/configs', json={'code': 'JSON-DEV-1'})
    client.post('/api/configs', json={'code': 'JSON-DEV-2'})
    r = client.get('/api/configs')
    assert r.status_code == 200
    codes = [c['content_code'] for c in r.get_json()['configs']]
    assert 'JSON-DEV-1' in codes and 'JSON-DEV-2' in codes


def test_get_config_exposes_resolved_llm(client, fake_nodify):
    fake_nodify.set_content('JSON-DEV-LLM', _payload({
        'steps': [{'name': 'a', 'context': 'x'}],
        'llm': {'provider': 'ollama', 'model': 'nodify-ai', 'timeout': 720},
    }), description='PLLM')
    client.post('/api/configs', json={'code': 'JSON-DEV-LLM'})
    cfg = client.get('/api/configs/JSON-DEV-LLM').get_json()
    assert cfg['llm']['provider'] == 'ollama'
    assert cfg['llm']['model'] == 'nodify-ai'
    assert cfg['llm']['timeout'] == 720


def test_delete_config_removes_from_local_cache(client, fake_nodify):
    """DELETE removes the config from the local cache.

    Note: `GET /api/configs/<code>` re-syncs from Nodify, so as long as
    the content still exists upstream, the config will reappear. We
    therefore check the cache directly after DELETE, then remove the
    upstream content and verify a re-sync fails with 404.
    """
    import store
    fake_nodify.set_content('JSON-DEV-1',
        _payload({'steps': [{'name': 'a', 'context': 'x'}]}), description='P1')
    client.post('/api/configs', json={'code': 'JSON-DEV-1'})
    client.post('/api/configs/JSON-DEV-1/run')

    r = client.delete('/api/configs/JSON-DEV-1')
    assert r.status_code == 200

    # Cache must be empty right after DELETE.
    assert store.get_config('JSON-DEV-1') is None

    # With the upstream content gone, a GET returns 404.
    fake_nodify.contents.pop('JSON-DEV-1', None)
    assert client.get('/api/configs/JSON-DEV-1').status_code == 404

# ---------------------------------------------------------------------------
# API: run & datas sync
# ---------------------------------------------------------------------------
def test_run_config_runs_pipeline(client, fake_nodify):
    fake_nodify.set_content('JSON-DEV-1',
        _payload({'steps': [{'name': 'hello', 'context': 'Say hi'}]}), description='P1')
    client.post('/api/configs', json={'code': 'JSON-DEV-1'})

    r = client.post('/api/configs/JSON-DEV-1/run')
    assert r.status_code == 202
    job_id = r.get_json()['job_id']

    run = client.get(f'/api/jobs/{job_id}').get_json()
    assert run['status'] == 'done'
    assert run['description'] == 'P1'
    assert run['steps'][0]['status'] == 'done'


def test_run_exposes_per_step_prompt_and_output(client, fake_nodify, fake_llm):
    fake_llm['responses']['hello'] = 'world'
    fake_nodify.set_content('JSON-DEV-PO', _payload({
        'initial_state': {'name': 'Bob'},
        'steps': [{'name': 'greet', 'context': 'Say hello to {{state.name}}'}],
    }), description='PPO')
    client.post('/api/configs', json={'code': 'JSON-DEV-PO'})
    job_id = client.post('/api/configs/JSON-DEV-PO/run').get_json()['job_id']

    run = client.get(f'/api/jobs/{job_id}').get_json()
    step = run['steps'][0]
    assert step['status'] == 'done'
    assert step['prompt'] == 'Say hello to Bob'
    assert step['output'] == 'world'
    assert step['error'] is None


def test_run_saves_summary_to_datas(client, fake_nodify):
    fake_nodify.set_content('JSON-DEV-DATA',
        _payload({'steps': [{'name': 'step1', 'context': 'test'}]}), description='PData')
    client.post('/api/configs', json={'code': 'JSON-DEV-DATA'})
    client.post('/api/configs/JSON-DEV-DATA/run')

    # Check that datas endpoint returns the run summary
    r = client.get('/api/configs/JSON-DEV-DATA/datas')
    assert r.status_code == 200
    datas = r.get_json()['datas']
    assert len(datas) > 0
    assert any('run_summary_' in d['key'] for d in datas)


def test_run_summary_contains_prompt_and_output(client, fake_nodify, fake_llm):
    fake_llm['responses']['ping'] = 'pong'
    fake_nodify.set_content('JSON-DEV-SUM', _payload({
        'steps': [{'name': 'ping-step', 'context': 'ping'}],
    }), description='PSum')
    client.post('/api/configs', json={'code': 'JSON-DEV-SUM'})
    client.post('/api/configs/JSON-DEV-SUM/run')

    datas = client.get('/api/configs/JSON-DEV-SUM/datas').get_json()['datas']
    summary_data = next(d for d in datas if d['key'].startswith('run_summary_'))
    summary = json.loads(summary_data['value'])
    step = summary['steps'][0]
    assert step['prompt'] == 'ping'
    assert step['output'] == 'pong'
    assert step['error'] is None


def test_run_config_with_before_and_after(client, fake_nodify):
    fake_nodify.set_content('JSON-DEV-2', _payload({
        'initial_state': {'value': 0},
        'steps': [{
            'name': 'process',
            'context': 'Value: {{state.value}}',
            # Inline scripts (current sandbox API).
            'script_before': "state['value'] = 42",
            'script_after': "state['result'] = llm_output",
        }],
    }), description='P2')
    client.post('/api/configs', json={'code': 'JSON-DEV-2'})

    job_id = client.post('/api/configs/JSON-DEV-2/run').get_json()['job_id']
    run = client.get(f'/api/jobs/{job_id}').get_json()
    assert run['status'] == 'done'
    # `result` on the job is the final state dict.
    assert run['result'] == {'value': 42, 'result': 'ok'}


def test_run_config_increments_counts(client, fake_nodify):
    fake_nodify.set_content('JSON-DEV-3',
        _payload({'steps': [{'name': 'a', 'context': 'x'}]}), description='P3')
    client.post('/api/configs', json={'code': 'JSON-DEV-3'})
    client.post('/api/configs/JSON-DEV-3/run')
    client.post('/api/configs/JSON-DEV-3/run')

    cfg = client.get('/api/configs/JSON-DEV-3').get_json()
    assert cfg['success_count'] == 2
    assert cfg['failure_count'] == 0
    assert cfg['last_run_status'] == 'done'


def test_run_config_failed_saves_error(client, fake_nodify, fake_llm):
    fake_nodify.set_content('JSON-DEV-4',
        _payload({'steps': [{'name': 'boom', 'context': 'x'}]}), description='P4')
    client.post('/api/configs', json={'code': 'JSON-DEV-4'})

    # Patch llm.chat to fail for this test (fake_llm already replaced it,
    # so we patch the module-level name again).
    import llm as llm_mod
    original = llm_mod.chat

    def boom(*args, **kwargs):
        raise RuntimeError("LLM down")

    llm_mod.chat = boom
    try:
        job_id = client.post('/api/configs/JSON-DEV-4/run').get_json()['job_id']
        run = client.get(f'/api/jobs/{job_id}').get_json()
        assert run['status'] == 'failed'
        assert 'LLM down' in (run['error'] or '')
        step = run['steps'][0]
        assert step['status'] == 'failed'
        assert step['error'] is not None
        assert 'LLM down' in step['error']
    finally:
        llm_mod.chat = original

    cfg = client.get('/api/configs/JSON-DEV-4').get_json()
    assert cfg['failure_count'] == 1


def test_run_passes_workflow_llm_config_and_timeout(client, fake_nodify, fake_llm):
    fake_nodify.set_content('JSON-DEV-T', _payload({
        'llm': {
            'provider': 'ollama',
            'model': 'nodify-ai',
            'host': 'https://ollama.example',
            'timeout': 720,
            'options': {'temperature': 0.2},
        },
        'steps': [{'name': 's', 'context': 'hi'}],
    }), description='PT')
    client.post('/api/configs', json={'code': 'JSON-DEV-T'})
    client.post('/api/configs/JSON-DEV-T/run')

    # fake_llm captured the arguments passed to llm.chat.
    assert fake_llm['calls'], "llm.chat was never called"
    call = fake_llm['calls'][-1]
    assert call['llm_cfg']['model'] == 'nodify-ai'
    assert call['llm_cfg']['host'] == 'https://ollama.example'
    assert call['llm_cfg']['options'] == {'temperature': 0.2}
    assert call['timeout'] == 720


# ---------------------------------------------------------------------------
# API: runs list (live + persisted merge)
# ---------------------------------------------------------------------------
def test_config_runs_list_returns_persisted_runs(client, fake_nodify):
    """Two completed runs → exactly two entries, no live/persisted duplicates."""
    fake_nodify.set_content('JSON-DEV-5',
        _payload({'steps': [{'name': 'a', 'context': 'x'}]}), description='P5')
    client.post('/api/configs', json={'code': 'JSON-DEV-5'})
    client.post('/api/configs/JSON-DEV-5/run')
    client.post('/api/configs/JSON-DEV-5/run')

    r = client.get('/api/configs/JSON-DEV-5/runs')
    assert r.status_code == 200
    runs = r.get_json()['runs']
    assert len(runs) == 2
    assert all(run['status'] == 'done' for run in runs)
    # Persisted summaries use 'run_summary_<prefix>' as their job_id.
    assert all(run['job_id'].startswith('run_summary_') for run in runs)

def test_config_runs_list_includes_running_job(client, fake_nodify, monkeypatch):
    """A job whose summary hasn't been published yet must appear as 'running'."""
    fake_nodify.set_content('JSON-DEV-LIVE',
        _payload({'steps': [{'name': 'a', 'context': 'x'}]}), description='PLive')
    client.post('/api/configs', json={'code': 'JSON-DEV-LIVE'})

    # Simulate an in-flight job: inject it into the registry without running
    # the pipeline (so it stays 'running' and no run_summary_* is written).
    job_id = 'fake-running-job'
    with runner._jobs_lock:
        runner._jobs[job_id] = {
            'job_id': job_id,
            'content_code': 'JSON-DEV-LIVE',
            'description': 'PLive',
            'status': 'running',
            'started': '2026-01-01T00:00:00+00:00',
            'finished': None,
            'error': None,
            'config': {},
            'llm_cfg': {},
            'llm_timeout': None,
            'initial_state': {},
            'steps': [{
                'name': 'a', 'status': 'running', 'duration': 0,
                'message': 'Running step', 'prompt': 'x',
                'output': None, 'error': None,
            }],
            'result': None,
        }

    r = client.get('/api/configs/JSON-DEV-LIVE/runs').get_json()
    ids = [run['job_id'] for run in r['runs']]
    assert job_id in ids
    live = next(run for run in r['runs'] if run['job_id'] == job_id)
    assert live['status'] == 'running'
    assert live['steps'][0]['status'] == 'running'
    assert live['steps'][0]['prompt'] == 'x'


# ---------------------------------------------------------------------------
# API: sync
# ---------------------------------------------------------------------------
def test_sync_all(client, fake_nodify):
    fake_nodify.set_content('JSON-DEV-6',
        _payload({'steps': [{'name': 'a', 'context': 'x'}]}), description='P6')
    client.post('/api/configs', json={'code': 'JSON-DEV-6'})
    r = client.post('/api/sync-all')
    assert r.status_code == 200
    assert r.get_json()['ok'] >= 1


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------
def test_health(client):
    r = client.get('/api/health')
    assert r.status_code == 200
    body = r.get_json()
    assert body['status'] == 'ok'
    assert 'default_provider' in body
    assert 'default_model' in body