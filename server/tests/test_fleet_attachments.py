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

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
SHA = hashlib.sha256(PNG).hexdigest()
PRIMARY = "dobby"


class _Router:
    def __init__(self, hosts):
        self._h = hosts

    def get(self, name):
        return self._h[name]

    def names(self):
        return list(self._h)

    async def pick(self, **_kw):
        return list(self._h)


class _Runner:
    """A daemon stand-in: every call is appended to the shared *log* as ``(host, method)``."""

    def __init__(self, name, log, *, put_exc=None, blob=None):
        self.name, self.log, self.put_exc, self.blob = name, log, put_exc, blob

    async def attachment_put(self, session_id, *, sha256, media_type, data_b64):
        self.log.append((self.name, "attachment_put"))
        if self.put_exc is not None:
            raise self.put_exc
        return {"stored": True}

    async def attachment_bytes(self, session_id, *, sha256, media_type):
        self.log.append((self.name, "attachment_bytes"))
        return self.blob

    async def send_prompt(self, session_id, text, images=None, **kw):
        self.log.append((self.name, "send_prompt"))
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


def _attachment() -> str:
    p = A.storage_path(SHA, "image/png")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(PNG)

    async def go():
        async with db_session() as db:
            row = Attachment(media_type="image/png", filename="shot.png",
                             byte_size=len(PNG), sha256=SHA, uploaded_by="u")
            db.add(row)
            await db.commit()
            return row.id

    return asyncio.run(go())


def _fleet(log, **runner_kw):
    """Primary ``dobby`` plus workers ``rocky`` and ``thready``; *runner_kw* maps a host
    name to extra ``_Runner`` kwargs."""
    hosts = {n: _Runner(n, log, **runner_kw.get(n, {})) for n in (PRIMARY, "rocky", "thready")}
    return FleetOrchestrator(_Router(hosts), primary=PRIMARY)


def test_send_prompt_pushes_to_the_owning_worker_then_forwards(home):
    aid, log = _attachment(), []
    fleet = _fleet(log)
    fleet._host_cache["s1"] = "rocky"
    res = asyncio.run(fleet.send_prompt("s1", "look", [aid]))
    assert log == [("rocky", "attachment_put"), ("rocky", "send_prompt")]
    assert res["images"] == [aid]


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
    assert log == [("thready", "attachment_put"), ("thready", "send_prompt")]


def test_send_prompt_refuses_on_an_old_daemon_without_sending(home):
    aid, log = _attachment(), []
    fleet = _fleet(log, rocky={"put_exc": DaemonError("UnknownMethod", "attachment_put")})
    fleet._host_cache["s1"] = "rocky"
    with pytest.raises(AttachmentUnreachable) as ei:
        asyncio.run(fleet.send_prompt("s1", "look", [aid]))
    assert ei.value.reason == "unsupported_daemon"
    assert log == [("rocky", "attachment_put")]


def test_create_session_pushes_before_the_daemon_create_on_a_worker(home):
    aid, log = _attachment(), []
    fleet = _fleet(log)
    rec = asyncio.run(fleet._dispatch(["rocky"], {"attachment_ids": [aid], "prompt": "hi"}))
    assert log == [("rocky", "attachment_put"), ("rocky", "create_session")]
    assert rec.host == "rocky"


def test_create_session_attachment_failure_is_not_swallowed_by_host_cascade(home):
    aid, log = _attachment(), []
    fleet = _fleet(log, rocky={"put_exc": DaemonUnavailable("connection refused")})
    with pytest.raises(AttachmentUnreachable):
        asyncio.run(fleet._dispatch(["rocky", PRIMARY], {"attachment_ids": [aid]}))
    assert log == [("rocky", "attachment_put")]


def _queue_row(aid: str) -> None:
    async def go():
        async with db_session() as db:
            db.add(DbSession(id="q1", name="q", account_name="a", cwd="/tmp", status="queued"))
            db.add(SessionQueue(session_id="q1", priority=1,
                                params={"attachment_ids": [aid, aid]},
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
        ("rocky", "attachment_put"), ("rocky", "maybe_start_queued"),
        ("thready", "attachment_put"), ("thready", "maybe_start_queued"),
    ]


def test_drain_queue_skips_a_host_whose_push_failed(home, caplog):
    aid, log = _attachment(), []
    _queue_row(aid)
    fleet = _fleet(log, rocky={"put_exc": DaemonUnavailable("connection refused")})
    with caplog.at_level(logging.WARNING):
        asked = asyncio.run(fleet.drain_queue_once())
    assert asked == [PRIMARY, "thready"]
    assert ("rocky", "maybe_start_queued") not in log
    assert ("thready", "maybe_start_queued") in log
    assert any("fleet.queue_drain host=rocky attachments not pushed" in r.getMessage()
               for r in caplog.records)


def test_pull_attachment_bytes_tries_session_host_then_others(home):
    log: list = []
    good = {"data_b64": base64.b64encode(PNG).decode("ascii")}
    fleet = _fleet(log, rocky={"blob": None}, thready={"blob": good})
    fleet._host_cache["s1"] = "rocky"
    data = asyncio.run(fleet.pull_attachment_bytes("s1", sha256=SHA, media_type="image/png"))
    assert data == PNG
    assert log == [("rocky", "attachment_bytes"), ("thready", "attachment_bytes")]
