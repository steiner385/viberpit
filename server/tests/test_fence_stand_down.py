"""Fenced stand-down (spec 002 FR-202, #949 Task 16).

A daemon whose beat is rejected — the primary bumped its fence — must close its
drivers through the bounded restart close, persist NOTHING for its sessions while
fenced, drop its records, re-register at the new fence and rehydrate only what is still
stamped to it. Drives ``_heartbeat_tick`` directly against a fenced row (no sleeps).
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select as sa_select, update as sa_update

from server.db import db_session
from server.db.models import HostHeartbeat, Session as DbSession
from server.sessions import host_heartbeat
from server.sessions import orchestrator as orchestrator_module
from server.sessions.orchestrator import (
    FENCE_REJECTED, FENCE_SELF, SessionOrchestrator, self_host_name,
)
from server.sessions.orphaned_asks import CLOSE_REASON_RESTART
from server.tests.fakes.fake_factory import fake_sdk_factory


class _Driver:
    """A live driver stand-in that records how it was closed."""

    def __init__(self):
        self.closed_with: list[str | None] = []

    async def aclose(self, reason=None):
        self.closed_with.append(reason)


def _new_orch() -> SessionOrchestrator:
    return SessionOrchestrator(sdk_factory=fake_sdk_factory(), poll_interval=9999.0)


async def _seed(sid: str, *, host: str | None, status: str = "in_progress") -> None:
    async with db_session() as db:
        db.add(DbSession(id=sid, name=sid, account_name="acct", engine_session_id=f"c-{sid}",
                         status=status, cwd=f"/tmp/{sid}", host=host))


async def _fence_bump(host: str) -> None:
    async with db_session() as db:
        await db.execute(sa_update(HostHeartbeat).where(HostHeartbeat.host == host)
                         .values(fence=HostHeartbeat.fence + 1))


def _stand_down_fields(caplog) -> dict:
    (rec,) = [r for r in caplog.records if getattr(r, "event", None) == "host.fenced_stand_down"]
    return rec.fields


async def _row_status(sid: str) -> str:
    async with db_session() as db:
        return (await db.execute(sa_select(DbSession.status).where(DbSession.id == sid))).scalar_one()


@pytest.mark.asyncio
async def test_fenced_tick_stands_down_and_rehydrates_only_own_rows(isolated_db, monkeypatch,
                                                                   caplog):
    """Acceptance 2 of the spec: a partitioned host whose sessions were adopted away
    returns, is fenced, and double-drives nothing."""
    monkeypatch.setenv("VIBERPIT_DAEMON_ROLE", "worker")
    me = self_host_name()
    await _seed("mine", host=me)             # still stamped here → comes back
    await _seed("taken", host="dobby")       # adopted away → must NOT come back
    orch = _new_orch()
    orch._hb_fence = await host_heartbeat.register(me)
    await orch.rehydrate()
    assert set(orch._records) == {"mine"}
    live = _Driver()
    orch._drivers["mine"] = live
    orch._records["taken"] = orch._records["mine"]   # a stale copy the fence must drop
    # Status writes attempted WHILE fenced must not reach the DB: the driver's close
    # emits a status through _persist_status; capture every row write.
    writes: list[tuple[str, str]] = []
    real_update = orchestrator_module.SessionOrchestrator._update_session_row

    async def spy_update(self, sid, values):
        writes.append((sid, str(values)))
        return await real_update(self, sid, values)
    monkeypatch.setattr(orchestrator_module.SessionOrchestrator, "_update_session_row", spy_update)

    await _fence_bump(me)
    with caplog.at_level(logging.WARNING, logger="server.sessions.orchestrator"):
        await orch._heartbeat_tick()      # beat rejected → _on_fenced

    # #3743: a real rejection says so, and the stand-down event carries the reason.
    crit = [r.getMessage() for r in caplog.records if r.levelno == logging.CRITICAL]
    assert len(crit) == 1 and "FENCED — our beat was rejected" in crit[0]
    assert _stand_down_fields(caplog) == {"host": me, "drivers_closed": 1,
                                          "reason": FENCE_REJECTED, "silent_s": None}
    # (2) drivers closed as a RESTART (asks settle "interrupted", not refused)
    assert live.closed_with == [CLOSE_REASON_RESTART]
    assert orch._drivers == {}
    # (4) re-registered at the NEW fence, heartbeat live again
    snap = (await host_heartbeat.snapshot()).hosts[me]
    assert snap.fence == 2 and orch._hb_fence == 2 and orch._hb_fenced is False
    assert await orch._heartbeat_tick() is None    # a normal beat works again
    # (5) rehydrate reloaded only rows still stamped here
    assert set(orch._records) == {"mine"}
    # (1) a fenced daemon persists nothing: the row kept its pre-fence status
    assert await _row_status("mine") == "in_progress"
    assert writes == []
    await orch.stop()


@pytest.mark.asyncio
async def test_persist_and_prompt_are_inert_while_fenced(isolated_db):
    orch = _new_orch()
    await _seed("s1", host=self_host_name())
    await orch.rehydrate()
    orch._hb_fenced = True
    orch._publish_event = lambda *_a, **_k: None   # type: ignore[method-assign]
    assert await orch._persist_status("s1", "done") == "done"
    assert await _row_status("s1") == "in_progress"      # untouched
    assert orch._records["s1"].status == "idle"          # rehydrate's normalization, not ours
    assert await orch.send_prompt("s1", "hello") == "draining"
    orch._dirty_ids().add("s1")
    assert await orch._flush_dirty_status() == 0
    await orch.stop()


@pytest.mark.asyncio
async def test_on_fenced_survives_a_failing_reregister_and_rehydrates_later(
        isolated_db, monkeypatch):
    """NFR-5: the stand-down never raises into the heartbeat loop. A DB blip on
    re-register leaves the daemon un-fenced with no fence; the next tick's register
    retry then owes the rehydrate the stand-down could not do."""
    me = self_host_name()
    await _seed("mine", host=me)
    orch = _new_orch()
    orch._hb_fenced = True
    orch._hb_fence = None
    real_register = host_heartbeat.register
    monkeypatch.setattr(host_heartbeat, "register", AsyncMock(side_effect=RuntimeError("db")))
    await orch._on_fenced()
    assert orch._hb_fenced is False and orch._hb_fence is None
    assert orch._hb_rehydrate_pending is True and orch._records == {}
    monkeypatch.setattr(host_heartbeat, "register", real_register)
    await orch._heartbeat_tick()                   # the register retry
    assert orch._hb_fence == 1 and orch._hb_rehydrate_pending is False
    assert set(orch._records) == {"mine"}
    await orch.stop()


@pytest.mark.asyncio
async def test_beats_failing_past_the_dead_threshold_are_a_fence_from_our_side(
        isolated_db, monkeypatch, caplog):
    """FR-101: a renewal that has been failing for host_dead_after_s IS a fence — the
    primary on the other side of the partition has declared us dead by now. The log
    must say it is an ASSUMPTION (#3743): rocky self-fenced on a 280 s loop stall while
    the primary declared nothing, and the old "our beat was rejected" text lied."""
    import time
    me = self_host_name()
    await _seed("mine", host=me)
    orch = _new_orch()
    orch._hb_fence = await host_heartbeat.register(me)
    await orch.rehydrate()
    live = _Driver()
    orch._drivers["mine"] = live
    monkeypatch.setattr(orchestrator_module, "host_dead_after_s", lambda: 300.0)
    monkeypatch.setattr(host_heartbeat, "beat", AsyncMock(side_effect=RuntimeError("db down")))
    orch._hb_last_ok = time.monotonic() - 10            # a fresh failure: just retry
    await orch._heartbeat_tick()
    assert orch._hb_fenced is False and live.closed_with == []
    orch._hb_last_ok = time.monotonic() - 301           # silent past the threshold
    with caplog.at_level(logging.WARNING, logger="server.sessions.orchestrator"):
        await orch._heartbeat_tick()
    crit = [r.getMessage() for r in caplog.records if r.levelno == logging.CRITICAL]
    assert len(crit) == 1 and "SELF-FENCED — no beat accepted for 301s" in crit[0]
    assert "rejected" not in crit[0]
    fields = _stand_down_fields(caplog)
    assert fields["reason"] == FENCE_SELF and fields["silent_s"] >= 301
    assert live.closed_with == [CLOSE_REASON_RESTART]   # stood down…
    assert orch._hb_fenced is False and orch._hb_fence == 1   # …and re-registered (DB back)
    assert set(orch._records) == {"mine"}
    await orch.stop()


@pytest.mark.asyncio
async def test_reassign_is_refused_while_fenced(isolated_db):
    orch = _new_orch()
    await _seed("s1", host=self_host_name())
    await orch.rehydrate()
    orch._hb_fenced = True
    assert await orch._reassign_locked(orch._records["s1"], "acct2", reason="rotation") is False
    assert orch._drivers == {}
    await orch.stop()


@pytest.mark.asyncio
async def test_stop_and_stand_down_share_the_bounded_close(isolated_db):
    """One close path (constitution VI): ``stop()`` and ``_on_fenced`` both go through
    ``_close_live_drivers_bounded``."""
    orch = _new_orch()
    d1, d2 = _Driver(), _Driver()
    orch._drivers.update({"a": d1, "b": d2})
    assert await orch._close_live_drivers_bounded(phase="t") == 2
    assert d1.closed_with == d2.closed_with == [CLOSE_REASON_RESTART]
    assert orch._drivers == {}
    await orch.stop()
