"""Edge-side attachment transport: push to a session host, pull back, typed refusals."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging

import pytest

from server.db import db_session
from server.db.models import Attachment
from server.ipc.client import DaemonError, DaemonUnavailable, reconstruct_create_session_error
from server.obs.logdedupe import LogThrottle
from server.sessions import attachment_transport as T
from server.sessions import attachments as A

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
PNG2 = PNG + b"\x00"


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


class FakeTarget:
    """A daemon stand-in with a disk: ``attachment_has`` answers from ``present``, a
    successful put lands the sha there, ``forget`` models the worker unlinking it."""

    def __init__(self, exc: Exception | None = None, has_exc: Exception | None = None):
        self.puts: list[dict] = []
        self.has_calls: list[str] = []
        self.present: set[str] = set()
        self.exc = exc
        self.has_exc = has_exc

    async def attachment_has(self, session_id, *, sha256, media_type):
        self.has_calls.append(sha256)
        if self.has_exc is not None:
            raise self.has_exc
        return {"present": sha256 in self.present}

    async def attachment_put(self, session_id, *, sha256, media_type, data_b64):
        if self.exc is not None:
            raise self.exc
        self.puts.append({"sha256": sha256, "media_type": media_type, "data_b64": data_b64})
        self.present.add(sha256)
        return {"stored": True}

    def forget(self, sha256: str) -> None:
        self.present.discard(sha256)


@pytest.fixture
def home(isolated_db, tmp_path, monkeypatch):
    monkeypatch.setenv("VIBERPIT_HOME", str(tmp_path))
    return tmp_path


def _row(data: bytes, *, write: bool = True, filename: str = "a.png") -> str:
    sha = _sha(data)
    if write:
        p = A.storage_path(sha, "image/png")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    async def go():
        async with db_session() as db:
            row = Attachment(media_type="image/png", filename=filename, byte_size=len(data),
                             sha256=sha, uploaded_by="u")
            db.add(row)
            await db.commit()
            return row.id

    return asyncio.run(go())


def _push(target, ids, *, host="rocky", primary="thready", throttle=None):
    throttle = throttle or LogThrottle()
    return asyncio.run(T.push_attachments(
        target, host, ids, primary=primary, log_throttle=throttle))


def test_push_sends_each_attachment_the_host_lacks(home):
    ids = [_row(PNG), _row(PNG2)]
    target = FakeTarget()
    _push(target, ids)
    assert len(target.puts) == 2
    assert {p["sha256"] for p in target.puts} == {_sha(PNG), _sha(PNG2)}
    assert base64.b64decode(target.puts[0]["data_b64"]) in (PNG, PNG2)
    # The existence check is asked per blob, before the put.
    assert sorted(target.has_calls) == sorted([_sha(PNG), _sha(PNG2)])


def test_push_skips_a_blob_the_host_already_has(home):
    aid = _row(PNG)
    target = FakeTarget()
    target.present.add(_sha(PNG))
    _push(target, [aid])
    assert target.puts == []
    assert target.has_calls == [_sha(PNG)]


def test_push_resends_after_the_host_lost_the_file(home):
    """The scenario a time-based ledger got wrong: the worker's delete_for_session (or the
    cutover's empty local attachments/) removes the file minutes after the push; the next
    prompt with the same bytes must push again, not skip and let the turn die on open()."""
    aid = _row(PNG)
    target = FakeTarget()
    _push(target, [aid])
    assert len(target.puts) == 1
    _push(target, [aid])                       # still there: no second put
    assert len(target.puts) == 1
    target.forget(_sha(PNG))                   # the worker unlinked it
    _push(target, [aid])
    assert len(target.puts) == 2
    assert all(p["sha256"] == _sha(PNG) for p in target.puts)


def test_push_old_daemon_without_attachment_has_is_unsupported(home, caplog):
    aid = _row(PNG)
    target = FakeTarget(has_exc=DaemonError("UnknownMethod", "attachment_has"))
    with caplog.at_level(logging.DEBUG), pytest.raises(T.AttachmentUnreachable) as ei:
        _push(target, [aid])
    assert ei.value.reason == "unsupported_daemon"
    assert target.puts == []
    assert any("attachments.push_unsupported host=rocky" in r.getMessage() for r in caplog.records)


def test_push_treats_a_failing_existence_check_as_transport(home):
    with pytest.raises(T.AttachmentUnreachable) as ei:
        _push(FakeTarget(has_exc=DaemonUnavailable("down")), [_row(PNG)])
    assert ei.value.reason == "transport"
    with pytest.raises(T.AttachmentUnreachable) as ei:
        _push(FakeTarget(has_exc=RuntimeError("boom")), [_row(PNG)])
    assert ei.value.reason == "transport"


def test_push_skips_the_primary_host(home):
    target = FakeTarget()
    _push(target, [_row(PNG)], host="thready", primary="thready")
    assert target.puts == []


def test_push_refuses_when_the_local_file_is_missing(home, caplog):
    aid = _row(PNG, write=False, filename="shot.png")
    with caplog.at_level(logging.WARNING), pytest.raises(T.AttachmentUnreachable) as ei:
        _push(FakeTarget(), [aid])
    e = ei.value
    assert e.reason == "no_local_file" and e.code == "attachment_unreachable"
    assert e.attachment_id == aid and e.host == "rocky" and e.filename == "shot.png"
    assert "shot.png" in str(e) and "rocky" in str(e)
    assert any("attachments.push_failed" in r.getMessage() for r in caplog.records)


def test_push_refuses_on_an_old_daemon_and_throttles_the_log(home, caplog):
    """A daemon that knows ``attachment_has`` but not ``attachment_put`` (impossible in
    practice — they ship together — but the put path keeps its own UnknownMethod map).
    ``push_failed`` is the ONE WARNING per standing failure; ``push_unsupported`` is INFO."""
    aid = _row(PNG)
    throttle = LogThrottle()
    target = FakeTarget(DaemonError("UnknownMethod", "attachment_put"))
    with caplog.at_level(logging.DEBUG):
        for _ in range(2):
            with pytest.raises(T.AttachmentUnreachable) as ei:
                _push(target, [aid], throttle=throttle)
            assert ei.value.reason == "unsupported_daemon"
    unsupported = [r for r in caplog.records if "attachments.push_unsupported" in r.getMessage()]
    assert len(unsupported) == 2
    assert [r.levelno for r in unsupported] == [logging.INFO, logging.DEBUG]
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1 and "attachments.push_failed" in warnings[0].getMessage()


def test_push_refuses_on_a_put_refusal_with_its_code(home):
    target = FakeTarget(A.AttachmentRefused("attachment_sha_mismatch"))
    with pytest.raises(T.AttachmentUnreachable) as ei:
        _push(target, [_row(PNG)])
    assert ei.value.reason == "put_refused:attachment_sha_mismatch"


def test_push_maps_a_refusal_through_a_real_remote_orchestrator(home):
    from server.sessions.remote import RemoteOrchestrator

    class Client:
        calls: list[str] = []

        async def call(self, name, **params):
            assert "session_id" not in params
            self.calls.append(name)
            if name == "attachment_has":
                assert set(params) == {"sha256", "media_type"}
                return {"present": False}
            raise DaemonError("AttachmentRefused", "bad", {"code": "attachment_sha_mismatch"})

    orch = RemoteOrchestrator.__new__(RemoteOrchestrator)
    orch._client = Client()
    with pytest.raises(T.AttachmentUnreachable) as ei:
        _push(orch, [_row(PNG)])
    assert ei.value.reason == "put_refused:attachment_sha_mismatch"
    assert Client.calls == ["attachment_has", "attachment_put"]


def test_push_maps_an_untyped_error_to_transport(home):
    with pytest.raises(T.AttachmentUnreachable) as ei:
        _push(FakeTarget(RuntimeError("boom")), [_row(PNG)])
    assert ei.value.reason == "transport"


def test_push_refuses_on_transport_failure(home):
    with pytest.raises(T.AttachmentUnreachable) as ei:
        _push(FakeTarget(DaemonUnavailable("down")), [_row(PNG)])
    assert ei.value.reason == "transport"
    with pytest.raises(T.AttachmentUnreachable) as ei:
        _push(FakeTarget(DaemonError("Boom", "x")), [_row(PNG)])
    assert ei.value.reason == "transport"


class FakePull:
    def __init__(self, result=None, exc: Exception | None = None):
        self.result, self.exc = result, exc
        self.calls: list[tuple[str, str, str]] = []

    async def attachment_bytes(self, session_id, *, sha256, media_type):
        self.calls.append((session_id, sha256, media_type))
        if self.exc:
            raise self.exc
        return self.result


def test_pull_tries_hosts_in_order_and_verifies(caplog):
    tampered = PNG[:-1] + b"\x01"
    b64 = lambda b: {"data_b64": base64.b64encode(b).decode()}  # noqa: E731
    hosts = [("a", FakePull(None)), ("b", FakePull(b64(tampered))),
             ("c", FakePull(exc=DaemonUnavailable("x"))), ("d", FakePull(b64(PNG)))]
    with caplog.at_level(logging.INFO):
        got = asyncio.run(T.pull_attachment(hosts, sha256=_sha(PNG), media_type="image/png"))
    assert got == PNG
    levels = {r.getMessage().split("reason=")[1]: r.levelno
              for r in caplog.records if "attachments.pull_failed" in r.getMessage()}
    assert levels == {"none": logging.INFO, "corrupt": logging.WARNING, "transport": logging.INFO}
    assert all(len(o.calls) == 1 for _, o in hosts)


def test_pull_survives_an_untyped_host_error():
    hosts = [("a", FakePull(exc=RuntimeError("x"))), ("b", FakePull({"data_b64": base64.b64encode(PNG).decode()}))]
    assert asyncio.run(T.pull_attachment(hosts, sha256=_sha(PNG), media_type="image/png")) == PNG


def test_pull_skips_old_daemons_and_returns_none_when_no_host_has_it():
    hosts = [("a", FakePull(None)), ("b", FakePull(exc=DaemonError("UnknownMethod", "x")))]
    assert asyncio.run(T.pull_attachment(hosts, sha256=_sha(PNG), media_type="image/png")) is None


def test_refusal_is_reconstructed_from_the_error_envelope():
    exc = reconstruct_create_session_error(
        DaemonError("AttachmentRefused", "bad", {"code": "attachment_too_large"}))
    assert isinstance(exc, A.AttachmentRefused) and exc.code == "attachment_too_large"
