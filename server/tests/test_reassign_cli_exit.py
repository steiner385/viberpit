"""A relaunched Claude CLI that exits during start is a retryable WARNING, not an ERROR.

Incident (2026-12-03, thready, #3636): ``_recover_auth_stale`` relaunched a session on
the same account; the new ``claude`` exited 1 during ``initialize`` (its login still
unusable) and the SDK raised ``ProcessError("… Check stderr output for details")``. The
``_reassign_locked`` classifier had a branch for every other expected start failure but
not this one, so it fell to ``log.exception("reassign.error")`` and filed an auto-error
issue — for a session the retry ladder and auth_stale cap already handled — whose
traceback never said why the CLI exited.

So: the driver keeps the CLI's stderr tail on every spawn and raises ``ClaudeCliExited``
carrying a bounded, scrubbed excerpt; the classifier logs that at WARNING and keeps the
retryable pause reason.
"""
from __future__ import annotations

import logging

import pytest
from claude_agent_sdk._errors import ProcessError

import server.sessions.orchestrator as orch_mod
from server.sessions.claude_driver import ClaudeAgentDriver, ClaudeCliExited
from server.sessions.permissions import PermissionRegistry
from server.tests.test_reassign_lease_held import _make_orch, _rec, _stub_env


# ---------------------------------------------------------------------------
# Driver: the exit carries the CLI's own reason
# ---------------------------------------------------------------------------


class _ExitingClient:
    """An SDK client whose CLI writes *lines* to stderr, then exits 1 at initialize."""

    def __init__(self, stderr, lines):
        self._stderr = stderr
        self._lines = lines
        self.exited = 0

    async def __aenter__(self):
        for line in self._lines:
            if self._stderr is not None:
                self._stderr(line)
        raise ProcessError("Command failed with exit code 1", exit_code=1,
                           stderr="Check stderr output for details")

    async def __aexit__(self, *exc):
        self.exited += 1


def _driver(lines, *, accepts_stderr=True):
    calls: list[dict] = []

    def make(cwd, config_dir, can_use_tool, mode, resume, *, on_pre_compact=None,
             **kw):
        calls.append(dict(kw))
        return _ExitingClient(kw.get("stderr"), lines)

    def make_narrow(cwd, config_dir, can_use_tool, mode, resume, *, on_pre_compact=None):
        calls.append({})
        return _ExitingClient(None, lines)

    d = ClaudeAgentDriver("s1", "acct1", "/tmp/r", "/tmp/cfg", mode="interactive",
                          sdk_factory=make if accepts_stderr else make_narrow, registry=PermissionRegistry(), identity="u")
    return d, calls


@pytest.mark.asyncio
async def test_a_cli_exit_at_start_carries_the_stderr_tail():
    d, calls = _driver(["booting", "Not logged in · Please run /login"])
    with pytest.raises(ClaudeCliExited) as info:
        await d.start()
    exc = info.value
    assert isinstance(exc, ProcessError)          # every ProcessError check still holds
    assert exc.exit_code == 1
    assert "Not logged in" in exc.stderr_excerpt
    assert "Not logged in" in str(exc)
    assert isinstance(exc.__cause__, ProcessError)
    assert callable(calls[0]["stderr"])


@pytest.mark.asyncio
async def test_the_excerpt_is_bounded_and_scrubbed():
    secret = "sk-ant-oat01-" + "A" * 80
    lines = [f"noise line {i}" for i in range(500)] + [f"token={secret}"]
    d, _ = _driver(lines)
    with pytest.raises(ClaudeCliExited) as info:
        await d.start()
    excerpt = info.value.stderr_excerpt
    assert secret not in excerpt
    assert "noise line 0\n" not in excerpt         # only the tail rides
    assert len(excerpt) <= 2100


@pytest.mark.asyncio
async def test_a_factory_without_stderr_is_not_handed_one():
    d, calls = _driver(["x"], accepts_stderr=False)
    with pytest.raises(ClaudeCliExited) as info:
        await d.start()
    assert calls == [{}]
    assert info.value.stderr_excerpt == ""
    assert "no stderr captured" in str(info.value)


# ---------------------------------------------------------------------------
# Orchestrator: classified as a retryable WARNING
# ---------------------------------------------------------------------------


async def _reassign_with_cli_exit(o, rec, monkeypatch, tmp_path):
    class _OldDriver:
        engine_session_id = "old-csid"
        cwd = str(tmp_path)
        mode = "interactive"
        identity = "user@example.com"

        async def interrupt(self): pass
        async def aclose(self): pass

    o._drivers[rec.id] = _OldDriver()

    class _NewDriver:
        engine_session_id = None
        mode = "interactive"

        async def start(self):
            raise ClaudeCliExited(1, "Not logged in · Please run /login")
        async def interrupt(self): pass
        async def aclose(self): pass
        async def set_model(self, m): pass

    monkeypatch.setattr(orch_mod.SessionOrchestrator, "_create_driver",
                        lambda self, **kw: _NewDriver())

    async def allow(session_id, *, why, adopt=False):
        return True

    o._claim_session = allow
    o._publish_event = lambda e: None
    _stub_env(monkeypatch)
    return await o._reassign(rec, "a", reason="auth_stale")


@pytest.mark.asyncio
async def test_cli_exit_on_reassign_warns_and_stays_retryable(monkeypatch, tmp_path,
                                                              caplog):
    o = _make_orch()
    rec = _rec(o, tmp_path)

    with caplog.at_level(logging.WARNING, logger="server.sessions.orchestrator"):
        outcome = await _reassign_with_cli_exit(o, rec, monkeypatch, tmp_path)

    assert outcome == "failed"
    assert o.paused == [("s1", orch_mod._REASSIGN_FAILED_PAUSE_REASON)]
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors == [], f"handled CLI exit logged as ERROR: {[r.message for r in errors]}"
    warned = [r for r in caplog.records if "reassign.cli_exit" in r.getMessage()]
    assert len(warned) == 1
    msg = warned[0].getMessage()
    assert "exit_code=1" in msg and "Not logged in" in msg and "trigger=auth_stale" in msg
    assert warned[0].exc_info is None
