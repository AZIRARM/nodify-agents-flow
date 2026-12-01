"""Sandboxed execution of per-step scripts.

Scripts run with a restricted namespace. They receive:
  - `state` (dict) : the current workflow state
  - `chat(prompt)` : calls the workflow's configured LLM
  - `llm_output`   : (exec_after only) the output of the step's prompt

Signatures:
  exec_before(script, state, llm_cfg)  -> new_state
  exec_after(script, state, output, llm_cfg) -> new_state
"""
import llm

# Whitelisted builtins available to user scripts.
_SAFE_BUILTINS = {
    'len': len, 'str': str, 'int': int, 'float': float, 'bool': bool,
    'list': list, 'dict': dict, 'tuple': tuple, 'set': set,
    'min': min, 'max': max, 'sum': sum, 'sorted': sorted,
    'range': range, 'enumerate': enumerate, 'zip': zip,
    'any': any, 'all': all, 'abs': abs, 'round': round,
    'print': print, 'repr': repr,
}


def _build_namespace(state: dict, llm_cfg: dict, extra: dict | None = None) -> dict:
    ns = {'__builtins__': _SAFE_BUILTINS, 'state': state}
    ns['chat'] = lambda prompt: llm.chat(prompt, llm_cfg)
    if extra:
        ns.update(extra)
    return ns


def exec_before(script: str, state: dict, llm_cfg: dict) -> dict:
    """Run a pre-step script. Must assign `state` (or mutate it)."""
    ns = _build_namespace(state, llm_cfg)
    exec(script, ns)
    return ns.get('state', state)


def exec_after(script: str, state: dict, output: str,
               llm_cfg: dict) -> dict:
    """Run a post-step script. `output` is exposed as `llm_output`."""
    ns = _build_namespace(state, llm_cfg, {'llm_output': output})
    exec(script, ns)
    return ns.get('state', state)