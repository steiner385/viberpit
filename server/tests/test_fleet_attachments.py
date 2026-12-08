"""Fleet wiring of the attachment transport: the edge pushes a prompt's attachments to the
session's host BEFORE the daemon call that needs them (send, create, queue nudge), refuses
the call when a push fails, and pulls bytes back host-addressed."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from server.db import db_session
from server.db.models import Attachment, SessionQueue
from server.db.models import Session as DbSession
from server.ipc.client import DaemonError, DaemonUnavailable
from server.sessions import attachments as A
from server.sessions.attachment_transport import AttachmentUnreachable
from server.sessions.fleet_orchestrator import FleetOrchestrator
from server.sessions.fleet_router import UnknownHost
from server.sessions.session_move import SessionMoving

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
SHA = hashlib.sha256(PNG).hexdigest()
PRIMARY = "dobby"


class _Router:
    def __init__(self, hosts):
        self._h = hosts

    def get(self, name):
        try:
            return self._h[name]
        except KeyError:
            raise UnknownHost(name) from None

    def names(self):
        return list(self._h)

    async def pick(self, **_kw):
        return list(self._h)


class _Runner:
    """A daemon stand-in: every call is appended to the shared *log* as ``(host, method)``."""

    def __init__(self, name, log, *, put_exc=None, has_exc=None, blob=None, send_exc=None):
        self.name, self.log, self.put_exc, self.blob = name, log, put_exc, blob
        self.has_exc, self.send_exc = has_exc, send_exc
        self.shas: list[str] = []   # the host's "disk": a successful put lands here

    async def attachment_has(self, session_id, *, sha256, media_type):
        self.log.append((self.name, "attachment_has"))
        if self.has_exc is not None:
            raise self.has_exc
        return {"present": sha256 in self.shas}

    async def attachment_put(self, session_id, *, sha256, media_type, data_b64):
        self.log.append((self.name, "attachment_put"))
        if self.put_exc is not None:
            raise self.put_exc
        self.shas.append(sha256)
        return {"stored": True}

    async def attachment_bytes(self, session_id, *, sha256, media_type):
        self.log.append((self.name, "attachment_bytes"))
        return self.blob

    async def send_prompt(self, session_id, text, images=None, **kw):
        self.log.append((self.name, "send_prompt"))
        if self.send_exc is not None:
            raise self.send_exc
        return {"ok": True, "images": images}

    async def create_session(self, **kw):
        self.log.append((self.name, "create_session"))
        return SimpleNamespace(id="s-new", host=None)

    async def maybe_start_queued(self):
        self.log.append((self.name, "maybe_start_queued"))
        return 0


@pytest.fixture
def home(isolated_db, tmp_path, monkeypatch):
    monkeypatch.setenv("VIBERPIT_HOME", str(tmp_path))
    return tmp_path


def _attachment(data: bytes = PNG, *, write: bool = True) -> str:
    sha = hashlib.sha256(data).hexdigest()
    if write:
        p = A.storage_path(sha, "image/png")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    async def go():
        async with db_session() as db:
            row = Attachment(media_type="image/png", filename="shot.png",
                             byte_size=len(data), sha256=sha, uploaded_by="u")
            db.add(row)
            await db.commit()
            return row.id

    return asyncio.run(go())


def _fleet(log, names=(PRIMARY, "rocky", "thready"), **runner_kw):
    """Primary ``dobby`` plus workers ``rocky`` and ``thready``; *runner_kw* maps a host
    name to extra ``_Runner`` kwargs."""
    hosts = {n: _Runner(n, log, **runner_kw.get(n, {})) for n in names}
    return FleetOrchestrator(_Router(hosts), primary=PRIMARY)


def test_send_prompt_pushes_to_the_owning_worker_then_forwards(home):
    aid, log = _attachment(), []
    fleet = _fleet(log)
    fleet._host_cache["s1"] = "rocky"
    res = asyncio.run(fleet.send_prompt("s1", "look", [aid]))
    assert log == [("rocky", "attachment_has"), ("rocky", "attachment_put"),
                   ("rocky", "send_prompt")]
    assert res["images"] == [aid]
    # The next prompt with the same bytes asks the host and, finding them, pushes nothing.
    log.clear()
    asyncio.run(fleet.send_prompt("s1", "again", [aid]))
    assert log == [("rocky", "attachment_has"), ("rocky", "send_prompt")]


def test_send_prompt_to_the_primary_pushes_nothing(home):
    aid, log = _attachment(), []
    fleet = _fleet(log)
    fleet._host_cache["s1"] = PRIMARY
    asyncio.run(fleet.send_prompt("s1", "look", [aid]))
    assert log == [(PRIMARY, "send_prompt")]


def test_send_prompt_pushes_to_the_sessions_current_host_after_a_move(home):
    aid, log = _attachment(), []
    fleet = _fleet(log)
    fleet._host_cache["s1"] = "thready"  # moved off rocky
    asyncio.run(fleet.send_prompt("s1", "look", [aid]))
    assert log == [("thready", "attachment_has"), ("thready", "attachment_put"),
                   ("thready", "send_prompt")]


def test_send_prompt_refuses_on_an_old_daemon_without_sending(home):
    aid, log = _attachment(), []
    # An old daemon lacks both RPCs; the existence check is the first one it fails.
    fleet = _fleet(log, rocky={"has_exc": DaemonError("UnknownMethod", "attachment_has")})
    fleet._host_cache["s1"] = "rocky"
    with pytest.raises(AttachmentUnreachable) as ei:
        asyncio.run(fleet.send_prompt("s1", "look", [aid]))
    assert ei.value.reason == "unsupported_daemon"
    assert log == [("rocky", "attachment_has")]


def test_create_session_pushes_before_the_daemon_create_on_a_worker(home):
    aid, log = _attachment(), []
    fleet = _fleet(log)
    rec = asyncio.run(fleet._dispatch(["rocky"], {"attachment_ids": [aid], "prompt": "hi"}))
    assert log == [("rocky", "attachment_has"), ("rocky", "attachment_put"),
                   ("rocky", "create_session")]
    assert rec.host == "rocky"


def test_create_session_attachment_failure_is_not_swallowed_by_host_cascade(home):
    aid, log = _attachment(), []
    fleet = _fleet(log, rocky={"put_exc": DaemonUnavailable("connection refused")})
    with pytest.raises(AttachmentUnreachable):
        asyncio.run(fleet._dispatch(["rocky", PRIMARY], {"attachment_ids": [aid]}))
    assert log == [("rocky", "attachment_has"), ("rocky", "attachment_put")]


def test_queue_for_capacity_surfaces_a_failed_push_not_no_host(home):
    """Persisting a queued row on a worker pushes first; a refused push must reach the API
    as the attachment 409, not be folded into the capacity NoHostAvailable."""
    from server.sessions.fleet_router import NoHostAvailable

    aid, log = _attachment(), []
    fleet = _fleet(log, names=("rocky",),
                   rocky={"put_exc": DaemonUnavailable("connection refused")})
    with pytest.raises(AttachmentUnreachable):
        asyncio.run(fleet._queue_for_capacity(
            NoHostAvailable("full"), engine=None, platform=None, sha=None,
            kwargs={"attachment_ids": [aid], "prompt": "hi"}))
    assert ("rocky", "create_session") not in log


def _queue_row(aid: str | list[str], sid: str = "q1", priority: int = 1) -> None:
    ids = aid if isinstance(aid, list) else [aid, aid]

    async def go():
        async with db_session() as db:
            db.add(DbSession(id=sid, name="q", account_name="a", cwd="/tmp", status="queued"))
            db.add(SessionQueue(session_id=sid, priority=priority,
                                params={"attachment_ids": ids},
                                enqueued_at=datetime.now(timezone.utc)))
            await db.commit()

    asyncio.run(go())


def test_drain_queue_pushes_queued_attachments_before_the_nudge(home):
    aid, log = _attachment(), []
    _queue_row(aid)
    fleet = _fleet(log)
    asked = asyncio.run(fleet.drain_queue_once())
    assert asked == [PRIMARY, "rocky", "thready"]
    assert log == [
        (PRIMARY, "maybe_start_queued"),
        ("rocky", "attachment_has"), ("rocky", "attachment_put"), ("rocky", "maybe_start_queued"),
        ("thready", "attachment_has"), ("thready", "attachment_put"),
        ("thready", "maybe_start_queued"),
    ]


def test_drain_queue_still_nudges_a_host_whose_push_failed(home, caplog):
    """A row whose files cannot reach the host is left for the next tick (the worker's
    attachments_unserved guard keeps it queued) — it must not stop the nudge, which other
    queued sessions on that host are waiting for."""
    aid, log = _attachment(), []
    _queue_row(aid)
    fleet = _fleet(log, rocky={"put_exc": DaemonUnavailable("connection refused")})
    with caplog.at_level(logging.INFO):
        asked = asyncio.run(fleet.drain_queue_once())
    assert asked == [PRIMARY, "rocky", "thready"]
    assert ("rocky", "maybe_start_queued") in log
    assert ("thready", "maybe_start_queued") in log
    drain = [r for r in caplog.records
             if "fleet.queue_drain host=rocky session=q1 attachments not pushed" in r.getMessage()]
    assert len(drain) == 1 and drain[0].levelno == logging.INFO
    assert "left for the next tick" in drain[0].getMessage()


def test_drain_queue_pushes_the_remaining_rows_after_a_bad_one(home):
    """One un-pushable row (its edge-local file is gone) must not keep the other queued rows'
    files off the host, nor the host un-nudged."""
    bad = _attachment(PNG + b"\x01", write=False)
    good = _attachment(PNG + b"\x02")
    _queue_row([bad], sid="q1", priority=1)
    _queue_row([good], sid="q2", priority=2)
    log: list = []
    fleet = _fleet(log, names=(PRIMARY, "rocky"))
    asked = asyncio.run(fleet.drain_queue_once())
    assert asked == [PRIMARY, "rocky"]
    assert fleet._router.get("rocky").shas == [hashlib.sha256(PNG + b"\x02").hexdigest()]
    assert log[-1] == ("rocky", "maybe_start_queued")


def test_pull_attachment_bytes_tries_session_host_then_others(home):
    log: list = []
    good = {"data_b64": base64.b64encode(PNG).decode("ascii")}
    fleet = _fleet(log, rocky={"blob": None}, thready={"blob": good})
    fleet._host_cache["s1"] = "rocky"
    data = asyncio.run(fleet.pull_attachment_bytes("s1", sha256=SHA, media_type="image/png"))
    assert data == PNG
    assert log == [("rocky", "attachment_bytes"), ("thready", "attachment_bytes")]


def _stamp(sid: str, host: str) -> None:
    async def go():
        async with db_session() as db:
            db.add(DbSession(id=sid, name="s", account_name="a", cwd="/tmp",
                             status="idle", host=host))
            await db.commit()

    asyncio.run(go())


def test_send_prompt_pushes_to_the_healed_host_before_resending(home):
    aid, log = _attachment(), []
    unknown = DaemonError("KeyError", "No session with id s1")
    fleet = _fleet(log, rocky={"send_exc": unknown})
    _stamp("s1", "thready")
    fleet._host_cache["s1"] = "rocky"  # stale route
    res = asyncio.run(fleet.send_prompt("s1", "look", [aid]))
    assert res["images"] == [aid]
    assert log == [("rocky", "attachment_has"), ("rocky", "attachment_put"),
                   ("rocky", "send_prompt"),
                   ("thready", "attachment_has"), ("thready", "attachment_put"),
                   ("thready", "send_prompt")]


def test_send_prompt_to_a_moving_session_refuses_before_any_push(home):
    aid, log = _attachment(), []
    fleet = _fleet(log)
    fleet._host_cache["s1"] = "rocky"
    fleet._moving["s1"] = "thready"
    with pytest.raises(SessionMoving):
        asyncio.run(fleet.send_prompt("s1", "look", [aid]))
    assert log == []


def test_drain_queue_pushes_every_queued_rows_attachments(home):
    a = [_attachment(PNG + bytes([i])) for i in range(3)]
    b = [_attachment(PNG + bytes([10 + i])) for i in range(3)]
    _queue_row(a, sid="q1", priority=1)
    _queue_row(b, sid="q2", priority=2)
    log: list = []
    fleet = _fleet(log, names=(PRIMARY, "rocky"))
    asyncio.run(fleet.drain_queue_once())
    want = {hashlib.sha256(PNG + bytes([i])).hexdigest() for i in (0, 1, 2, 10, 11, 12)}
    assert set(fleet._router.get("rocky").shas) == want
    assert log[-1] == ("rocky", "maybe_start_queued")


def test_drain_queue_failure_warnings_are_throttled_across_ticks(home, caplog):
    aid = _attachment()
    _queue_row(aid)
    log: list = []
    fleet = _fleet(log, names=(PRIMARY, "rocky"),
                   rocky={"put_exc": DaemonUnavailable("connection refused")})
    with caplog.at_level(logging.DEBUG):
        asyncio.run(fleet.drain_queue_once())
        asyncio.run(fleet.drain_queue_once())
    # One standing failure → exactly ONE WARNING (push_failed) across both ticks; the
    # queue-drain line is INFO and nothing else under server.sessions warns.
    warnings = [r.getMessage() for r in caplog.records
                if r.levelno >= logging.WARNING and r.name.startswith("server.sessions")]
    assert len(warnings) == 1 and "attachments.push_failed host=rocky" in warnings[0]
    drain = [r for r in caplog.records
             if "fleet.queue_drain host=rocky session=q1 attachments not pushed" in r.getMessage()]
    assert [r.levelno for r in drain] == [logging.INFO, logging.DEBUG]


def test_pull_attachment_bytes_skips_a_session_host_that_left_the_registry(home):
    log: list = []
    good = {"data_b64": base64.b64encode(PNG).decode("ascii")}
    fleet = _fleet(log, thready={"blob": good})
    fleet._host_cache["s1"] = "gone"
    data = asyncio.run(fleet.pull_attachment_bytes("s1", sha256=SHA, media_type="image/png"))
    assert data == PNG
    assert ("thready", "attachment_bytes") in log
