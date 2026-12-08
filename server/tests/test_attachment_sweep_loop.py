"""Reference-aware attachment file sweep: hourly on every daemon, once at edge start.

``attachments.sweep_unreferenced_files`` (attachments over the daemon RPC) unlinks
content-addressed files no row references. Attachment files live on whichever host
received or pulled them, so the sweep is per-host local cleanup like the worktree
janitor: every daemon (primary or worker) runs ``_attachment_sweep_loop`` from
``start()`` and ``stop()`` reaps it through the hand-maintained task list. The edge
runs one pass in its lifespan so a SIGKILLed prior run's leftovers go at boot.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from server.aio import cancel_and_reap
from server.app import create_app
from server.db import dispose_db, init_db
from server.sessions import attachments as A
from server.sessions import orchestrator as orch_mod
from server.sessions.orchestrator import SessionOrchestrator
from server.tests.fakes.fake_factory import fake_sdk_factory

_IDENT = {"Tailscale-User-Login": "sweep@example.com"}
_LOOP_NAME = "attachment-sweep-loop"
_LOGGER = "server.sessions.orchestrator"


def _bare_orch() -> SessionOrchestrator:
    """An orchestrator built via ``__new__`` — enough state for the loop body alone."""
    orch = SessionOrchestrator.__new__(SessionOrchestrator)
    orch._shutting_down = False
    return orch


@contextlib.asynccontextmanager
async def _fake_db_session():
    yield "db"


def _install_fake_sweep(monkeypatch, results):
    """Patch the sweep at the name the loop imports; ``results`` are returned (or
    raised) in order, and ``fired`` is set after each call."""
    calls: list[object] = []
    fired = asyncio.Event()

    async def fake_sweep(db, **_kw):
        calls.append(db)
        outcome = results[min(len(calls), len(results)) - 1]
        fired.set()
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(A, "sweep_unreferenced_files", fake_sweep)
    return calls, fired


@pytest.mark.asyncio
async def test_sweep_loop_runs_a_pass_at_start_and_logs_removals(monkeypatch, tmp_path, caplog):
    calls, fired = _install_fake_sweep(monkeypatch, [2])
    monkeypatch.setattr(orch_mod, "db_session", _fake_db_session)
    monkeypatch.setattr(orch_mod, "attachments_dir", lambda: tmp_path / "att")
    orch = _bare_orch()
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        task = asyncio.create_task(orch._attachment_sweep_loop(interval=3600.0))
        try:
            # No leading sleep: the first pass fires before the loop ever parks.
            await asyncio.wait_for(fired.wait(), 2.0)
            await asyncio.sleep(0)
            assert calls == ["db"]
            assert not task.done()
        finally:
            assert await cancel_and_reap(task, phase="test", timeout=2.0)
    msgs = [r.getMessage() for r in caplog.records if r.name == _LOGGER]
    assert f"attachments.sweep removed=2 dir={tmp_path / 'att'}" in msgs


@pytest.mark.asyncio
async def test_sweep_loop_survives_a_raising_pass(monkeypatch, caplog):
    calls, fired = _install_fake_sweep(monkeypatch, [OSError("disk went away"), 0])
    monkeypatch.setattr(orch_mod, "db_session", _fake_db_session)
    orch = _bare_orch()
    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        task = asyncio.create_task(orch._attachment_sweep_loop(interval=0.01))
        try:
            await asyncio.wait_for(fired.wait(), 2.0)
            fired.clear()
            await asyncio.wait_for(fired.wait(), 2.0)
            await asyncio.sleep(0)
            assert len(calls) >= 2
            assert not task.done(), "a raising pass killed the loop"
        finally:
            assert await cancel_and_reap(task, phase="test", timeout=2.0)
    ours = [r for r in caplog.records if r.name == _LOGGER]
    warnings = [r for r in ours if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].getMessage() == "attachments.sweep failed"
    assert warnings[0].exc_info is not None
    assert not [r for r in ours if r.levelno >= logging.ERROR]
    # A zero-removal pass is silent at INFO — the hourly tick must not spam the log.
    assert not [r for r in ours if r.getMessage().startswith("attachments.sweep removed=")]


@pytest.mark.asyncio
async def test_orchestrator_start_registers_and_stop_reaps_the_loop(tmp_path, monkeypatch):
    """Harness mirrors test_orchestrator_stop_completeness: real start()/stop() against
    a scratch DB; the loop is pinned by NAME and by the attribute stop() clears."""
    monkeypatch.setenv("VIBERPIT_HOME", str(tmp_path))  # a real start(): never the shared root
    calls, fired = _install_fake_sweep(monkeypatch, [0])
    await init_db(f"sqlite+aiosqlite:///{tmp_path / 'c.db'}")
    try:
        orch = SessionOrchestrator(sdk_factory=fake_sdk_factory(), poll_interval=9999.0)
        await orch.start()
        named = [t for t in asyncio.all_tasks() if t.get_name() == _LOOP_NAME]
        assert len(named) == 1
        assert orch._attachment_sweep_task is named[0]
        # First pass at start, not after the first interval.
        await asyncio.wait_for(fired.wait(), 2.0)
        assert calls
        await orch.stop()
        assert named[0].done()
        assert orch._attachment_sweep_task is None
        assert not [t for t in asyncio.all_tasks() if t.get_name() == _LOOP_NAME]
    finally:
        await dispose_db()


def test_edge_startup_sweeps_once(tmp_path, monkeypatch, caplog):
    """Harness mirrors test_app_x11_lifespan: in-process orchestrator, TestClient
    lifespan. The in-process orchestrator's own loop ALSO fires a first pass (that is
    the daemon half of this feature), so the edge's pass is told apart by the task it
    runs in and by its own startup log line."""
    monkeypatch.setenv("VIBERPIT_HOME", str(tmp_path))  # a real lifespan: never the shared root
    seen: list[str] = []

    async def fake_sweep(db, **_kw):
        t = asyncio.current_task()
        seen.append(t.get_name() if t is not None else "?")
        return 3

    monkeypatch.setattr(A, "sweep_unreferenced_files", fake_sweep)
    orch = SessionOrchestrator(sdk_factory=fake_sdk_factory())
    app = create_app(orchestrator=orch)
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'edge.db'}"
    with caplog.at_level(logging.INFO, logger="server"), \
         patch.dict(os.environ, {"VIBERPIT_DB_URL": db_url}), \
         TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/api/health", headers=_IDENT).status_code == 200
    edge_calls = [n for n in seen if n != _LOOP_NAME]
    assert len(edge_calls) == 1, seen
    startup_lines = [r.getMessage() for r in caplog.records
                     if r.getMessage() == "startup: swept 3 unreferenced attachment file(s)"]
    assert len(startup_lines) == 1
