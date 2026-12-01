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
# Safety
# ---------------------------------------------------------------------------
def test_exec_before_blocks_import():
    with pytest.raises(Exception):
        exec_before("import os", {}, {})


def test_exec_after_blocks_open():
    with pytest.raises(Exception):
        exec_after("open('/etc/passwd')", {}, 'x', {})