# Nodify Agents Flow

**Nodify Agents Flow** is a lightweight, sequential AI agent pipeline runner backed by [Nodify](https://nodify-api.azirar.ovh). Pipelines are stored as Nodify content objects, executed against a per-workflow LLM (Ollama, OpenAI, DeepSeek, Gemini), enriched by optional Python pre/post-execution scripts, and the execution summaries are automatically pushed back to Nodify's `datas` endpoint. Datas are the single source of truth: the local cache is a mirror of Nodify, and every run history entry is materialized as a `run_summary_*` data row.

---

## Table of Contents

- [Overview](#overview)
- [Architecture & Tech Stack](#architecture--tech-stack)
- [Key Features](#key-features)
- [Environment Variables](#environment-variables)
- [Pipeline Configuration Format](#pipeline-configuration-format)
- [Per-Workflow LLM Configuration](#per-workflow-llm-configuration)
- [Nodify Integration & Synchronization](#nodify-integration--synchronization)
- [API Reference](#api-reference)
- [Local Development](#local-development)
- [Testing](#testing)
- [Docker Deployment](#docker-deployment)

---

## Overview

1. **Content Binding**: Pipelines are registered by Nodify **content code** (e.g. `JSON-DEV-1794941037653`).
2. **Local Caching & Execution**: The runner pulls the pipeline payload from Nodify, caches the parsed config, then executes the workflow step-by-step with the LLM configured **for that workflow**.
3. **Sandbox Scripts**: Each step can run optional Python snippets — `script_before` (mutates `state`) and `script_after` (processes the LLM `output`).
4. **Single Source of Truth = `datas`**: When a pipeline finishes (success **or** failure), the runner writes a `run_summary_<job_id_prefix>` entry to Nodify `datas`, then immediately re-syncs it back into the local cache. There is **no separate `runs` table** — the run history *is* the set of `run_summary_*` datas.
5. **Background Sync**: A background thread re-syncs every registered config (config payload + datas) at a configurable interval.

---

## Architecture & Tech Stack

- **Framework**: Python 3.13, Flask (REST API + Web UI server)
- **Database**: SQLite3 (thread-safe, cached mirror of Nodify configs + datas)
- **LLM Engine**: Pluggable per workflow — Ollama (default), OpenAI, DeepSeek, Gemini — all over plain HTTP via `urllib.request`
- **External API**: Nodify REST (`/contents/code/{code}`, `/datas/`)
- **Testing**: `pytest` with `monkeypatch` mocks for Nodify and the LLM client
- **Deployment**: Docker Compose (optional embedded Ollama, or external Ollama host)

### Core Components

| Module | Role |
| :--- | :--- |
| `runner.py` | Flask routes, in-memory job registry, background sync thread, `run_pipeline()` orchestrator, run-summary normalization helpers. |
| `nodify.py` | Thin HTTP wrapper for the Nodify API (`get_content_by_code`, `save_data`, `get_datas_by_content`, `delete_data`). |
| `store.py` | Thread-safe SQLite persistence: `configs` + `datas`. |
| `llm.py` | Pluggable LLM client: `llm.chat(prompt, llm_cfg)` with per-workflow provider/model/host/options/timeout. |
| `sandbox.py` | Isolated execution helper for `script_before` / `script_after` user scripts. |

---

## Key Features

- **Per-workflow LLM configuration**: Every workflow defines its own `llm` block (provider, model, host, API key, base URL, sampling options, timeout). Environment variables are only fallbacks for workflows that omit the block.
- **English-only reporting**: Error strings sent to Nodify are normalized to English, overriding OS-specific messages like Windows `WinError 10061`.
- **Compact summary payloads**: `run_summary_*` datas contain step names, statuses, per-step durations (seconds), messages, per-step prompt/output, and the overall status + error.
- **Live progress**: The in-memory job registry exposes per-step `prompt` / `output` / `error` as each step completes, so the UI updates every polling tick.
- **Automatic background sync**: Configs + datas are re-synced on startup and every `SYNC_INTERVAL_SECONDS` (default `600`).
- **Event-driven refresh after each run**: `_publish_summary()` writes the summary to Nodify and immediately calls `sync_one()`, so the UI reflects the new run without waiting for the next background tick.
- **Graceful failure handling**: Any exception in a step marks the run `failed`, records an English error, and still publishes a valid `run_summary_*` entry.
- **Resilient sync**: `get_datas_by_content` raises on HTTP errors (no more silent empty `[]`); `upsert_data_entries` guards against duplicate `id` in upstream payloads.

---

## Environment Variables

Only three environment variables are required for the runner itself. Everything LLM-related lives in each workflow's JSON config.

| Variable | Description | Default |
| :--- | :--- | :--- |
| `NODIFY_API_URL` | Base URL of the Nodify API (*required*) | — |
| `RUNNER_PORT` | Flask HTTP port | `5000` |
| `SYNC_INTERVAL_SECONDS` | Background sync interval (seconds) | `600` |

### Optional LLM fallbacks

These are only used when a workflow does not define its own `llm` block. Safe to omit if all your workflows are self-configured.

| Variable | Description | Default |
| :--- | :--- | :--- |
| `LLM_PROVIDER` | Default provider | `ollama` |
| `LLM_MODEL` | Default model | provider-dependent |
| `LLM_API_KEY` | Default API key | `""` |
| `LLM_BASE_URL` | Default base URL (OpenAI-compatible) | provider default |
| `OLLAMA_HOST` | Default Ollama host | `http://localhost:11434` |
| `OLLAMA_MODEL` | Default Ollama model | `qwen2.5:0.5b` |
| `LLM_TIMEOUT` | Default per-call timeout (seconds) | `600` |

> `SYNC_RUN` is a **test-only** flag (`app.config['SYNC_RUN']=True`) that makes `run_pipeline` synchronous to avoid races in pytest. It is never set from environment variables in production.

The runner loads `.env` automatically via `python-dotenv` (called at the top of both `llm.py` and `runner.py`).

---

## Pipeline Configuration Format

The Nodify content `payload` field contains a JSON structure defining the LLM, initial state, and execution steps:

```json
{
  "name": "Customer Support Router",
  "llm": {
    "provider": "ollama",
    "model": "nodify-ai",
    "host": "https://ollama.azirar.ovh",
    "timeout": 720,
    "options": {
      "temperature": 0.2,
      "top_p": 0.9,
      "num_predict": 512
    }
  },
  "initial_state": {
    "user_message": "i cant access my acount since yesterday!!! i need help fast"
  },
  "steps": [
    {
      "name": "normalize",
      "context": "Fix spelling and grammar. Return only the corrected text:\n\n{{state.user_message}}",
      "script_before": "state['user_message'] = state.get('user_message', '').strip()"
    },
    {
      "name": "extract",
      "context": "Extract category and urgency from message: {{state.output_normalize}}"
    },
    {
      "name": "respond",
      "context": "Generate a concise customer response based on: {{state.output_extract}}",
      "script_after": "state['final_response'] = llm_output\nstate['final_response_length'] = len(llm_output)"
    }
  ]
}
```

**Placeholders** — `{{state.<path>}}` is substituted before each step:
- dotted paths access nested dicts (`{{state.user.id}}`)
- missing paths resolve to `""`
- dicts/lists are JSON-serialized inline

**State flow**:
- `script_before` mutates `state` before rendering the prompt.
- After the LLM response, either `script_after` runs (with `llm_output` available), **or** the default writes `state.output_<sanitized_step_name> = output`.

**Scripts** run in a restricted namespace: they have access to `state`, `llm_output` (after only), `chat(prompt)`, and a whitelist of safe builtins (`len`, `str`, `dict`, `sorted`, `range`, …). No `import`, `open`, `eval`, or `exec`.

---

## Per-Workflow LLM Configuration

Each workflow declares its own `llm` block. If the block is omitted, the runner falls back to environment defaults (see above).

### Supported providers

| Provider | `host` | `api_key` | `base_url` | `options` mapping |
| :--- | :--- | :--- | :--- | :--- |
| `ollama` | required | — | — | sent as Ollama `options` (`temperature`, `top_p`, `num_predict`, `seed`, …) |
| `openai` | — | required | optional (default `https://api.openai.com/v1`) | spread at request top level (`temperature`, `top_p`, `max_tokens`, …) |
| `deepseek` | — | required | optional (default `https://api.deepseek.com/v1`) | spread at request top level |
| `gemini` | — | required | — | sent as `generationConfig` (`temperature`, `topP`, `topK`, `maxOutputTokens`, …) |

### Example — Ollama

```json
"llm": {
  "provider": "ollama",
  "model": "nodify-ai",
  "host": "https://ollama.azirar.ovh",
  "timeout": 720,
  "options": { "temperature": 0.7, "num_predict": 512 }
}
```

### Example — OpenAI-compatible

```json
"llm": {
  "provider": "deepseek",
  "model": "deepseek-chat",
  "api_key": "sk-...",
  "options": { "temperature": 0.2, "max_tokens": 300 }
}
```

### Example — Gemini

```json
"llm": {
  "provider": "gemini",
  "model": "gemini-1.5-flash",
  "api_key": "AIza-...",
  "options": { "temperature": 0.3, "maxOutputTokens": 256 }
}
```

> ⚠️ Ollama uses `num_predict`, not `max_tokens`. Putting `max_tokens` in an Ollama `options` block is silently ignored.

---

## Nodify Integration & Synchronization

### Sync triggers

| Trigger | Path | Frequency |
| :--- | :--- | :--- |
| Startup | `sync_all()` in a daemon thread | once |
| Background loop | `sync_all()` | every `SYNC_INTERVAL_SECONDS` |
| After a run | `_publish_summary()` → `sync_one()` | after every run |
| Manual | `POST /api/sync-all` or `POST /api/configs/<code>/sync` | on demand |
| Content add | `POST /api/configs` | on demand |

`sync_one(content_code)`:
1. `GET /contents/code/{code}` → parse `payload`, upsert the `configs` row.
2. `GET /datas/contentCode/{code}` → `upsert_data_entries()` replaces all local datas for that content code.
3. Any HTTP error is stored in `configs.last_sync_error` and surfaced via the API.

### Run summaries written to Nodify (`POST /datas/`)

Each completed or failed run appends a `run_summary_<job_id_prefix>` entry whose `value` is a JSON string:

**Success payload**
```json
{
  "status": "success",
  "creationDate": "2026-11-17T22:14:11+00:00",
  "durationSeconds": 3.45,
  "steps": [
    {
      "name": "normalize",
      "status": "done",
      "duration": 1.12,
      "message": "Success",
      "prompt": "Fix spelling and grammar...",
      "output": "I can't access my account since yesterday. I need help fast.",
      "error": null
    },
    {
      "name": "respond",
      "status": "done",
      "duration": 2.33,
      "message": "Success",
      "prompt": "Generate a concise customer response...",
      "output": "Hi, I'm sorry you can't access your account...",
      "error": null
    }
  ]
}
```

**Failure payload**
```json
{
  "status": "failed",
  "creationDate": "2026-11-17T22:14:11+00:00",
  "durationSeconds": 0.05,
  "error": "Run failed: The read operation timed out",
  "steps": [
    {
      "name": "normalize",
      "status": "failed",
      "duration": 0.05,
      "message": "Failed: The read operation timed out",
      "prompt": "Fix spelling and grammar...",
      "output": null,
      "error": "The read operation timed out"
    },
    {
      "name": "respond",
      "status": "pending",
      "duration": 0,
      "message": "Pending",
      "prompt": null,
      "output": null,
      "error": null
    }
  ]
}
```

### How run history is exposed

There is **no `runs` table**. Run history is derived on the fly from two sources, merged at API time:

- `GET /api/configs/{code}/runs` → every `run_summary_*` data **plus** any in-memory job for that config that has not yet been published/synced. Each entry is normalized to:
  ```json
  {
    "job_id": "ab12cd34-...",
    "content_code": "JSON-DEV-...",
    "description": "Customer Support Router",
    "status": "running | done | failed",
    "started": "2026-11-17T22:14:11+00:00",
    "finished": "2026-11-17T22:14:14+00:00",
    "duration": 3.45,
    "error": null,
    "steps": [ ... ]
  }
  ```
- `GET /api/configs/{code}` → adds computed `success_count` / `failure_count` / `last_run_at` / `last_run_status`, plus the **resolved** `llm` block (provider/model/host/timeout) for display.
- `GET /api/jobs/{job_id}` → if the job is still **in memory** it returns live progress; otherwise it **falls back to the persisted `run_summary_*`** row via `store.find_data_by_key(job_id)`.

---

## API Reference

### Configurations & Sync

- `GET /api/configs` — List configs with **computed** `success_count`, `failure_count`, `last_run_at`, `last_run_status`, plus `datas_count`.
- `POST /api/configs` — Import/sync a config by code (`{"code": "JSON-DEV-..."}`). Returns `201` with the config (incl. computed stats) or `400` on sync failure.
- `GET /api/configs/<content_code>` — Config detail: config JSON, computed stats, resolved `llm`, and inline `datas` array.
- `DELETE /api/configs/<content_code>` — Remove the local config **and all its datas** (cascade).
- `POST /api/configs/<content_code>/sync` — Force re-sync of one config (returns the refreshed config with computed stats and resolved `llm`).
- `POST /api/sync-all` — Force re-sync of all configs → `{"ok": N, "errors": M}`.

### Pipeline Execution & Data

- `POST /api/configs/<content_code>/run` — Start an asynchronous run. Returns `202` with `{ "job_id": "<uuid>" }`.
- `GET /api/configs/<content_code>/runs` — Normalized run history (in-memory jobs + persisted `run_summary_*` datas, merged).
- `GET /api/configs/<content_code>/datas` — Raw synced datas for the content code.
- `GET /api/jobs/<job_id>` — Live job if still in memory, otherwise the persisted `run_summary_*` in `datas`. `404` if neither exists.
- `DELETE /api/jobs/<job_id>` — Remove a job from the in-memory registry (persisted summaries remain).

### System Health

- `GET /api/health` — `{"status": "ok", "default_provider": "...", "default_model": "..."}`.

---

## Local Development

### 1. Prerequisites

- **Python 3.13+** — on Windows, the Microsoft Store alias for `python3` often intercepts the command. Use the official launcher:
  ```bash
  py -3 --version
  ```
  If `py` is not available, install Python from https://www.python.org/downloads/ and tick **"Add python.exe to PATH"**.
- **A reachable Ollama host** (or any supported provider) — for the demos below we use `https://ollama.azirar.ovh` with the `nodify-ai` model, but you can point to a local Ollama (`http://localhost:11434`) or any other provider.

### 2. Clone and install

```bash
git clone <your-repo> nodify-agents-flow
cd nodify-agents-flow
```

Create and activate a virtual environment:

```bash
# Windows (Git Bash / PowerShell)
py -3 -m venv .venv
source .venv/Scripts/activate       # Git Bash
# .venv\Scripts\Activate.ps1        # PowerShell

# Linux / macOS
python3 -m venv .venv
source .venv/bin/activate
```

Install dependencies:

```bash
pip install -r requirements.txt
```

`requirements.txt`:

```txt
flask==3.0.0
python-dotenv==1.0.1
```

### 3. Configure `.env`

Create a `.env` file at the project root:

```env
# Nodify API (required)
NODIFY_API_URL=https://nodify-api.azirar.ovh

# Runner
RUNNER_PORT=5700
SYNC_INTERVAL_SECONDS=30
```

Only these three variables are required. LLM settings live in each workflow's JSON config (see [Per-Workflow LLM Configuration](#per-workflow-llm-configuration)).

> **Git Bash note**: if `source .env` fails, the file likely has CRLF line endings. Fix with `sed -i 's/\r$//' .env`. `python-dotenv` handles CRLF automatically, so you usually don't need `source` at all.

### 4. Run

```bash
python runner.py
```

Expected startup output:

```
[startup] REGISTRY_PATH = C:\travail\nodify-agents-flow\...
[startup] NODIFY_API_URL = https://nodify-api.azirar.ovh
[startup] default LLM = ollama / qwen2.5:0.5b
[sync] startup sync starting
 * Running on http://0.0.0.0:5700
```

Open http://localhost:5700.

### 5. Quick smoke test

```bash
curl http://localhost:5700/api/health
# {"default_model":"qwen2.5:0.5b","default_provider":"ollama","status":"ok"}
```

If your Ollama host is remote, verify the model exists:

```bash
curl https://ollama.azirar.ovh/api/tags
curl https://ollama.azirar.ovh/api/generate -d '{
  "model": "nodify-ai",
  "prompt": "Say hello in one sentence.",
  "stream": false
}'
```

### 6. Using the UI

1. Enter a Nodify **content code** (e.g. `JSON-DEV-1794941037653`) and click **Add & sync**.
2. The workflow's `description` appears as the card title; the resolved LLM (provider · model · host) is shown under the code.
3. Click the card → **Run**. The run appears immediately in the **Runs** list with a `running` badge.
4. Click the run to see per-step prompt/output/error, updating live every 2.5 s.

### 7. Troubleshooting

| Symptom | Cause / Fix |
| :--- | :--- |
| `NODIFY_API_URL is not set.` | `.env` not loaded — ensure `python-dotenv` is installed and `load_dotenv()` is at the top of `runner.py` |
| `python3` opens the Microsoft Store | Use `py -3` instead, or disable the Store alias in **Settings → Apps → App execution aliases** |
| `source .venv/bin/activate: No such file` | On Windows the path is `.venv/Scripts/activate`, not `.venv/bin/activate` |
| `The read operation timed out` on a long step | Increase `"timeout"` in the workflow's `llm` block (e.g. `720`) **and** the reverse-proxy `proxy_read_timeout` if any |
| `ModuleNotFoundError: sandbox` / `store` | Missing files in the repo root — `sandbox.py` and `store.py` must exist |
| `[sync] ... exception` at startup | Nodify unreachable, or the content code does not exist |

### 8. Production (optional)

`python runner.py` uses Flask's dev server, which is fine for a single-user internal runner but not recommended for production. For a systemd service:

`/etc/systemd/system/nodify-runner.service`:

```ini
[Unit]
Description=Nodify Agents Flow Runner
After=network.target

[Service]
Type=simple
User=www-data
WorkingDirectory=/opt/nodify-runner
EnvironmentFile=/opt/nodify-runner/.env
ExecStart=/opt/nodify-runner/.venv/bin/python runner.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now nodify-runner
sudo journalctl -u nodify-runner -f
```

> The background sync thread and startup sync only run under `python runner.py`. If you switch to gunicorn/waitress, move those threads into a proper startup hook — otherwise the sync will never run.

---

## Testing

The suite uses `pytest` with mocked Nodify / LLM fixtures and a per-test SQLite file.

```bash
pytest -v
```

Expected: **40+ tests** across `tests/test_runner.py` and `tests/test_sandbox.py`.

### Test fixtures (`tests/conftest.py`)

- `fake_nodify` — in-memory replacement for `NodifyClient` (`contents`, `datas_store` exposed for assertions).
- `fake_llm` — deterministic `llm.chat`, configurable `responses` dict.
- `client` — Flask test client wired to a fresh SQLite, with `SYNC_RUN=True` so runs execute synchronously and assertions don't race.

### What is covered

- `render_context` (substitution, missing keys, dict serialization)
- `parse_pipeline_config` (JSON string, dict, invalid cases, optional `llm` block)
- `llm.resolve_config` (per-workflow block merged with env fallbacks, timeout parsing)
- Config CRUD + cascade delete (`datas` removed with the config)
- Pipeline execution (with / without `script_before` / `script_after`)
- `run_summary_*` persistence in `datas` (success **and** failure), including per-step `prompt`/`output`/`error`
- `_compute_run_stats` (success / failure / last-run derivation)
- `_normalize_run_summary` (`done` ↔ `success`, finished timestamp computation)
- `_parse_summary_value` (dict, JSON string, invalid)
- `/api/configs/{code}/runs` (in-memory jobs merged with persisted datas)
- `/api/jobs/{id}` fallback to persisted datas
- `/api/sync-all` (with and without configs)
- `sandbox.exec_before` / `exec_after` (state mutation, `llm_output`, missing `run()`)

---

## Docker Deployment

### Files

- `Dockerfile` — Python 3.13-slim, copies the app, exposes port `5000`.
- `docker-compose.yml` — runner + optional embedded Ollama behind a `local-ollama` profile.
- `entrypoint.sh` — for the Ollama service: starts `ollama serve`, waits for readiness, pulls `$OLLAMA_MODEL` if absent, then execs the server.
- `.env` — Nodify URL, runner port, sync interval. (LLM is per-workflow now.)

### `.env` (example)

```env
NODIFY_API_URL=https://nodify-api.azirar.ovh
RUNNER_PORT=5700
SYNC_INTERVAL_SECONDS=30
COMPOSE_PROFILES=local-ollama
```

> If you keep an embedded Ollama, you also need `OLLAMA_MODEL` (for the pull in `entrypoint.sh`) and `OLLAMA_HOST=http://ollama:11434` (as a fallback for workflows that omit the `llm` block). Both are optional if every workflow is self-configured and points to an external Ollama.

### `docker-compose.yml` (summary)

- `ollama` service (profile `local-ollama`): mounts `ollama_data` + `entrypoint.sh`, `healthcheck` via `ollama list`.
- `runner` service: mounts `./data:/app/data`, reads `DB_PATH=/app/data/agentflow.db`, `depends_on: ollama (service_healthy)`.
- `volumes`: `ollama_data`.

### Common commands

**Local Ollama (embedded)**

```bash
docker compose --profile local-ollama up -d --build
```

**External Ollama**

```bash
# Remove OLLAMA_HOST from .env, or set it to the external endpoint
docker compose up -d --build
```

**Migrating the DB path**

The container path is fixed (`DB_PATH=/app/data/agentflow.db`); only the **host** side of the volume changes:

```yaml
volumes:
  - /srv/nodify/data:/app/data                 # Linux / macOS
  - C:/nodify/data:/app/data                   # Windows
  - "C:/Users/Mon Nom/nodify/data:/app/data"   # with spaces
```

**Inspect / reset**

```bash
docker compose ps
docker compose logs -f runner
docker compose down           # keep volumes (ollama models + local DB)
docker compose down -v        # ⚠ also wipes ollama_data and the DB
```

### Persistence notes

- `ollama_data` — Docker-managed volume for downloaded models. Survives `down` but not `down -v`.
- `./data` — bind mount, holds `agentflow.db`. Survives everything unless you delete the folder.
- On the **first startup**, `entrypoint.sh` pulls `$OLLAMA_MODEL` (can take a few minutes for larger models — the `healthcheck.start_period: 60s` gives it room).
```
