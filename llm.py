"""LLM client with pluggable providers, configured per workflow.

Each workflow's JSON config may contain an `llm` block:
    {
      "provider": "ollama" | "openai" | "deepseek" | "gemini",
      "model": "...",
      "host": "...",          # ollama only
      "api_key": "...",
      "base_url": "...",      # OpenAI-compatible only
      "options": { "temperature": 0.7, ... },
      "timeout": 720          # seconds, per LLM call
    }

Environment variables act only as fallbacks for workflows that do not
define their own `llm` block:
  LLM_PROVIDER, LLM_MODEL, LLM_API_KEY, LLM_BASE_URL,
  OLLAMA_HOST, OLLAMA_MODEL, LLM_TIMEOUT
"""
import json
import os
import urllib.error
import urllib.request

from dotenv import load_dotenv

# Load .env as early as possible so env fallbacks below are populated.
load_dotenv()

# --- Environment fallbacks (legacy / default) ------------------------------
_ENV_PROVIDER = os.environ.get('LLM_PROVIDER', 'ollama').strip().lower()
_ENV_MODEL = os.environ.get('LLM_MODEL', '').strip() or None
_ENV_API_KEY = os.environ.get('LLM_API_KEY', '').strip()
_ENV_BASE_URL = os.environ.get('LLM_BASE_URL', '').strip()
_ENV_OLLAMA_HOST = os.environ.get('OLLAMA_HOST', 'http://localhost:11434')
_ENV_OLLAMA_MODEL = os.environ.get('OLLAMA_MODEL', 'qwen2.5:0.5b')
_ENV_TIMEOUT = int(os.environ.get('LLM_TIMEOUT', '600'))

DEFAULT_MODELS = {
    'ollama':   _ENV_OLLAMA_MODEL,
    'openai':   'gpt-4o-mini',
    'deepseek': 'deepseek-chat',
    'gemini':   'gemini-1.5-flash',
}

DEFAULT_BASE_URLS = {
    'openai':   'https://api.openai.com/v1',
    'deepseek': 'https://api.deepseek.com/v1',
}

OPENAI_COMPATIBLE = {'openai', 'deepseek'}


def default_provider() -> str:
    return _ENV_PROVIDER


def default_model() -> str:
    return _ENV_MODEL or DEFAULT_MODELS.get(_ENV_PROVIDER, '')


def resolve_config(llm_cfg: dict | None) -> dict:
    """Merge a workflow `llm` block with environment fallbacks.

    Returns a normalized dict with keys:
      provider, model, host, api_key, base_url, options, timeout
    """
    llm_cfg = llm_cfg or {}
    provider = (llm_cfg.get('provider') or _ENV_PROVIDER).strip().lower()
    model = (llm_cfg.get('model') or _ENV_MODEL
             or DEFAULT_MODELS.get(provider, ''))
    try:
        timeout = int(llm_cfg.get('timeout') or _ENV_TIMEOUT)
    except (TypeError, ValueError):
        timeout = _ENV_TIMEOUT
    return {
        'provider': provider,
        'model': model,
        'host': llm_cfg.get('host') or _ENV_OLLAMA_HOST,
        'api_key': llm_cfg.get('api_key') or _ENV_API_KEY,
        'base_url': llm_cfg.get('base_url') or _ENV_BASE_URL,
        'options': llm_cfg.get('options') or {},
        'timeout': timeout,
    }


def _post_json(url: str, body: dict, headers: dict | None = None,
               timeout: int = 120) -> dict:
    data = json.dumps(body).encode('utf-8')
    h = {'Content-Type': 'application/json', 'Accept': 'application/json'}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h, method='POST')
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def _chat_ollama(cfg: dict, prompt: str, timeout: int) -> str:
    url = f"{cfg['host'].rstrip('/')}/api/generate"
    body = {'model': cfg['model'], 'prompt': prompt, 'stream': False}
    # Ollama exposes sampling params under the "options" key.
    if cfg.get('options'):
        body['options'] = cfg['options']
    result = _post_json(url, body, timeout=timeout)
    return (result.get('response') or '').strip()


def _chat_openai_compatible(cfg: dict, prompt: str, timeout: int) -> str:
    provider = cfg['provider']
    base = (cfg['base_url'] or DEFAULT_BASE_URLS.get(provider, '')).rstrip('/')
    if not base:
        raise ValueError(f"base_url required for provider '{provider}'")
    if not cfg['api_key']:
        raise ValueError(f"api_key required for provider '{provider}'")
    body = {
        'model': cfg['model'],
        'messages': [{'role': 'user', 'content': prompt}],
        'stream': False,
    }
    # OpenAI-compatible endpoints accept sampling params at the top level
    # (temperature, top_p, max_tokens, ...).
    body.update(cfg.get('options') or {})
    result = _post_json(
        f"{base}/chat/completions",
        body,
        headers={'Authorization': f"Bearer {cfg['api_key']}"},
        timeout=timeout,
    )
    choices = result.get('choices') or []
    if not choices:
        raise RuntimeError("no choices in LLM response")
    return (choices[0].get('message', {}).get('content') or '').strip()


def _chat_gemini(cfg: dict, prompt: str, timeout: int) -> str:
    if not cfg['api_key']:
        raise ValueError("api_key required for provider 'gemini'")
    url = (f"https://generativelanguage.googleapis.com/v1beta/"
           f"models/{cfg['model']}:generateContent?key={cfg['api_key']}")
    body = {'contents': [{'parts': [{'text': prompt}]}]}
    # Gemini uses "generationConfig" for sampling params.
    if cfg.get('options'):
        body['generationConfig'] = cfg['options']
    result = _post_json(url, body, timeout=timeout)
    candidates = result.get('candidates') or []
    if not candidates:
        raise RuntimeError("no candidates in LLM response")
    parts = (candidates[0].get('content') or {}).get('parts') or []
    return ''.join(p.get('text', '') for p in parts).strip()


def chat(prompt: str, llm_cfg: dict | None = None,
         timeout: int | None = None) -> str:
    """Send a prompt to the LLM configured for a workflow.

    `llm_cfg` is the workflow's `llm` block (or None to use env defaults).
    `timeout` overrides cfg['timeout'] when provided.
    """
    cfg = resolve_config(llm_cfg)
    if timeout is None:
        timeout = cfg['timeout']
    provider = cfg['provider']
    try:
        if provider == 'ollama':
            return _chat_ollama(cfg, prompt, timeout)
        if provider in OPENAI_COMPATIBLE:
            return _chat_openai_compatible(cfg, prompt, timeout)
        if provider == 'gemini':
            return _chat_gemini(cfg, prompt, timeout)
        raise ValueError(f"unknown provider: {provider}")
    except urllib.error.HTTPError as e:
        body = e.read().decode('utf-8', errors='replace')[:500]
        print(f"[llm] {provider} HTTP {e.code}: {body}", flush=True)
        raise
    except Exception as e:
        print(f"[llm] {provider} error: {e}", flush=True)
        raise