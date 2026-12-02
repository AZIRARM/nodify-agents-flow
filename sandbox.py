"""Full-access Python script executor for workflow steps.

WARNING: This module does NOT sandbox user scripts. Scripts run with
the full Python standard library, network access, filesystem access,
and the ability to spawn processes.

Security model (by design):
  - Nodify content payloads are the trust boundary. Only authorized
    Nodify users can write payloads, and every change is auditable
    upstream.
  - The runner is expected to run in an isolated environment (container
    or dedicated VM). Do not expose the runner port publicly.

Scripts receive:
  - `state` (dict)       : current workflow state
  - `llm_output` (str)   : step output (exec_after only)
  - `chat(prompt)`       : call the workflow's configured LLM
  - `llm_cfg` (dict)     : resolved LLM config (provider, model, ...)

Everything else is standard Python: import whatever you need.

Each script execution is logged (content_code is not available here, so
we log the script name via the step name passed by the caller — the
caller is responsible for including enough context in the script itself
if it wants richer audit trails).
"""
import time
import traceback

import llm


def _build_namespace(state: dict, llm_cfg: dict, extra: dict | None = None) -> dict:
    """Build the exec() namespace.

    The full `__builtins__` is exposed on purpose. Scripts are trusted
    because the Nodify payload is the trust boundary.
    """
    ns = {
        '__builtins__': __builtins__,
        'state': state,
        'llm_cfg': llm_cfg,
    }
    ns['chat'] = lambda prompt: llm.chat(prompt, llm_cfg)
    if extra:
        ns.update(extra)
    return ns


def _run_script(kind: str, script: str, state: dict, llm_cfg: dict,
                extra: dict | None = None) -> dict:
    """Execute a script and return the (possibly reassigned) state.

    Logs the start, duration and any failure. The exception is re-raised
    so the caller (runner) can mark the step as failed and record the
    error in the run summary.
    """
    started = time.time()
    provider = (llm_cfg or {}).get('provider', '?')
    model = (llm_cfg or {}).get('model', '?')
    print(
        f"[sandbox] {kind}: running script "
        f"({len(script)} chars, llm={provider}/{model})",
        flush=True,
    )
    try:
        ns = _build_namespace(state, llm_cfg, extra)
        exec(script, ns)
        out_state = ns.get('state', state)
        duration = round(time.time() - started, 3)
        print(f"[sandbox] {kind}: OK in {duration}s", flush=True)
        return out_state
    except Exception as e:
        duration = round(time.time() - started, 3)
        print(
            f"[sandbox] {kind}: FAILED in {duration}s — "
            f"{type(e).__name__}: {e}\n{traceback.format_exc()}",
            flush=True,
        )
        raise


def exec_before(script: str, state: dict, llm_cfg: dict) -> dict:
    """Run a pre-step script. Must assign `state` (or mutate it)."""
    return _run_script('before', script, state, llm_cfg)


def exec_after(script: str, state: dict, output: str,
               llm_cfg: dict) -> dict:
    """Run a post-step script. `output` is exposed as `llm_output`."""
    return _run_script('after', script, state, llm_cfg,
                       extra={'llm_output': output})