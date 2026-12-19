"""browser_eligible — the ONE predicate deciding which sessions get Claude in Chrome."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from server.browsers import policy
from server.browsers.policy import browser_eligible
from server.sessions.engine import AgentEngine
from server.sessions.types import ASSISTANT_KIND, SessionRecord
from viberpit.account_registry import PROVIDER_ANTHROPIC, UnknownAccountError


def _rec(**kw) -> SessionRecord:
    base = dict(id="s1", name="n", account="a", engine=AgentEngine.CLAUDE_CODE,
                engine_session_id="e", cols=80, rows=24, cwd="/tmp",
                launched_by_human=True)
    base.update(kw)
    return SessionRecord(**base)


@pytest.fixture(autouse=True)
def _anthropic():
    with patch.object(policy, "provider_of", return_value=PROVIDER_ANTHROPIC):
        yield


@pytest.mark.parametrize("kind", [None, "coding"])
def test_ui_started_claude_anthropic_session_is_eligible(kind):
    assert browser_eligible(_rec(kind=kind), enabled=True) is True


@pytest.mark.parametrize("kw", [
    {"origin": "backlog-runner"},
    {"origin": "auto-123"},
    {"parent_session_id": "p1", "is_fork": False},
    {"kind": ASSISTANT_KIND},
    {"engine": AgentEngine.CODEX},
])
def test_ineligible_records(kw):
    assert browser_eligible(_rec(**kw), enabled=True) is False


def test_fork_stays_eligible():
    assert browser_eligible(_rec(parent_session_id="p1", is_fork=True), enabled=True) is True


def test_flag_off_is_ineligible():
    assert browser_eligible(_rec(), enabled=False) is False


def test_non_anthropic_provider_is_ineligible():
    with patch.object(policy, "provider_of", return_value="copilot"):
        assert browser_eligible(_rec(), enabled=True) is False


def test_unknown_account_is_ineligible():
    with patch.object(policy, "provider_of", side_effect=UnknownAccountError("a")):
        assert browser_eligible(_rec(), enabled=True) is False


def test_flag_defaults_to_settings(monkeypatch):
    monkeypatch.delenv("VIBERPIT_ENABLE_CLAUDE_IN_CHROME", raising=False)
    assert browser_eligible(_rec()) is False
    monkeypatch.setenv("VIBERPIT_ENABLE_CLAUDE_IN_CHROME", "true")
    assert browser_eligible(_rec()) is True


def test_unmarked_record_is_ineligible_even_when_everything_else_fits():
    assert browser_eligible(_rec(launched_by_human=None), enabled=True) is False
    assert browser_eligible(_rec(launched_by_human=False), enabled=True) is False
    assert browser_eligible(_rec(launched_by_human=True), enabled=True) is True


def test_marker_survives_the_wire_round_trip():
    rec = _rec()
    assert SessionRecord.from_dict(rec.to_dict()).launched_by_human is True
