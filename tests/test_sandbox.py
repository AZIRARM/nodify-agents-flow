import pytest

from sandbox import exec_before, exec_after


# ---------------------------------------------------------------------------
# exec_before
# ---------------------------------------------------------------------------
def test_exec_before_modifies_state():
    out = exec_before("state['x'] = state.get('x', 0) + 1", {'x': 1}, {})
    assert out == {'x': 2}


def test_exec_before_empty_returns_state_unchanged():
    state = {'x': 1}
    assert exec_before('', state, {}) == state
    assert exec_before('   ', state, {}) == state


def test_exec_before_has_access_to_chat(fake_llm):
    fake_llm['responses']['ask'] = 'answer'
    out = exec_before("state['reply'] = chat('ask something')", {}, {})
    assert out['reply'] == 'answer'


# ---------------------------------------------------------------------------
# exec_after
# ---------------------------------------------------------------------------
def test_exec_after_uses_output():
    out = exec_after("state['out'] = llm_output.upper()", {}, 'hi', {})
    assert out == {'out': 'HI'}


def test_exec_after_empty_returns_state_unchanged():
    state = {'x': 1}
    assert exec_after('', state, 'hi', {}) == state


def test_exec_after_has_access_to_chat(fake_llm):
    fake_llm['responses']['ask'] = 'answer'
    out = exec_after("state['reply'] = chat('ask something')", {}, 'x', {})
    assert out['reply'] == 'answer'


# ---------------------------------------------------------------------------
# Full-access capabilities (by design — see sandbox.py docstring)
# ---------------------------------------------------------------------------
def test_exec_before_allows_import():
    out = exec_before(
        "import os\nstate['platform'] = os.name",
        {}, {},
    )
    assert out['platform'] in ('posix', 'nt')


def test_exec_before_allows_filesystem_access(tmp_path):
    f = tmp_path / 'input.txt'
    f.write_text('hello')
    out = exec_before(
        f"state['content'] = open({str(f)!r}).read()",
        {}, {},
    )
    assert out['content'] == 'hello'


def test_exec_after_allows_network_module_import():
    # We only import the module — we do not hit the network in tests.
    out = exec_after(
        "import urllib.request\nstate['has_urllib'] = hasattr(urllib.request, 'urlopen')",
        {}, 'x', {},
    )
    assert out['has_urllib'] is True


def test_exec_before_propagates_exceptions():
    with pytest.raises(RuntimeError, match="boom"):
        exec_before("raise RuntimeError('boom')", {}, {})