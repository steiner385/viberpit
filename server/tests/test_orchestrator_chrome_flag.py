"""``--chrome`` rides an eligible session's spawn, merged into extra_args (never replacing)."""
from __future__ import annotations

import os
from unittest.mock import patch

import pytest

from server.browsers import policy
from server.sessions.engine import AgentEngine
from server.sessions.types import SessionRecord
from server.tests.fakes.fake_sdk import FakeSDKClient
from viberpit.account_registry import PROVIDER_ANTHROPIC


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, cwd, config_dir, can_use_tool, mode, resume, extra_env=None, *,
                 on_pre_compact=None, options_overlay=None, fork_session=False,
                 extra_args=None, enable_file_checkpointing=False):
        self.calls.append({"extra_args": extra_args})
        return FakeSDKClient([])


def _rec(**kw) -> SessionRecord:
    base = dict(id="s1", name="n", account="a", engine=AgentEngine.CLAUDE_CODE,
                engine_session_id="e", cols=80, rows=24, cwd="/tmp",
                launched_by_human=True)
    base.update(kw)
    return SessionRecord(**base)


def _orch(rec, base):
    from server.sessions.orchestrator import SessionOrchestrator
    o = object.__new__(SessionOrchestrator)
    o._records = {rec.id: rec}
    o._sdk_factory = base
    o._display_env = lambda session_id: {}   # type: ignore[method-assign]
    o._oat_env = lambda session_id: {}       # type: ignore[method-assign]
    return o


@pytest.fixture(autouse=True)
def _flag_on(monkeypatch):
    monkeypatch.setenv("VIBERPIT_ENABLE_CLAUDE_IN_CHROME", "true")
    with patch.object(policy, "provider_of", return_value=PROVIDER_ANTHROPIC):
        yield


def _spawn(rec, **kw):
    base = _Recorder()
    f = _orch(rec, base)._session_factory(rec.id)
    f("/w", "/cfg", None, "interactive", kw.pop("resume", None), on_pre_compact=None, **kw)
    return base.calls[-1]["extra_args"]


def test_eligible_session_gets_chrome():
    assert _spawn(_rec())["chrome"] is None


def test_fork_replay_and_chrome_coexist():
    ea = _spawn(_rec(), resume="src", fork_session=True,
                extra_args={"resume-session-at": "x"})
    assert ea == {"resume-session-at": "x", "replay-user-messages": None, "chrome": None}


def test_chrome_lands_with_rewind_off():
    with patch.dict(os.environ, {"VIBERPIT_REWIND_ENABLED": "false"}):
        ea = _spawn(_rec(), resume="src", fork_session=True,
                    extra_args={"resume-session-at": "x"})
    assert ea == {"resume-session-at": "x", "chrome": None}


def test_automation_session_has_no_chrome():
    ea = _spawn(_rec(origin="auto-1"))
    assert "chrome" not in (ea or {})


def test_flag_off_has_no_chrome(monkeypatch):
    monkeypatch.setenv("VIBERPIT_ENABLE_CLAUDE_IN_CHROME", "false")
    assert "chrome" not in (_spawn(_rec()) or {})


def test_helper_calls_never_carry_chrome():
    import inspect
    from server.sessions import helper_call
    assert "chrome" not in inspect.getsource(helper_call)


def test_unmarked_session_has_no_chrome():
    assert "chrome" not in (_spawn(_rec(launched_by_human=None)) or {})
