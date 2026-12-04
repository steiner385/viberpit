"""Read-only device watch mode on ``/ws`` (Android plan 3, Task 3).

A ``device``-scope ``ccas2:`` token (the Android shell's background credential) may open
``/ws`` — and ONLY ``/ws`` — as a watch socket: a status snapshot, then projected status
frames and attention frames, nothing else, and any client frame closes it. These tests
prove the refusals as hard as the happy path: ``/ws/stt``, the kill switch, revocation
while open, client frames, the per-token connection cap, and that the act-token and
browser paths are untouched.

The orchestrator is a recording fake bound to ``app.state.sessions`` after startup (the
endpoint reads the live attribute at connect time), so "no prompt reached the
orchestrator" is an assertion on its call log, not an inference.
"""
from __future__ import annotations

import asyncio
import functools
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from server.app import create_app
from server.bridge import device_watch
from server.ipc.client import DaemonError, DaemonUnavailable
from server.tests.test_assistant_external_token import _mint_and_insert

_ENV = {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:", "VIBERPIT_DEV": "1",
        "VIBERPIT_TAILNET_ALLOWLIST": "", "VIBERPIT_SESSION_SECRET": "x" * 32,
        "VIBERPIT_ASSISTANT_EXTERNAL_TOKENS": "true",
        "VIBERPIT_DEVICE_TOKENS_ENABLED": "true"}
_BROWSER = {"Tailscale-User-Login": "u@example.com"}

# The full lifecycle status frame shape the orchestrator publishes (orchestrator.py,
# the `_publish_event({"type": "status", ...})` in the status pump).
_FULL_STATUS = {"type": "status", "sessionId": "s-live", "status": "waiting_input",
                "updatedAt": "2026-12-02T10:00:00Z", "revAt": 7,
                "suspectedCompleteReason": None,
                "handBackReason": "needs a decision on the schema",
                "interruptedByRestart": False, "pausedReason": "usage",
                "pausedUntil": "2026-12-02T11:00:00Z", "usageStalled": True}


class _FakeOrch:
    """Records every call. Only the lifecycle bus and ``list_sessions`` are real; any
    other attribute (send_prompt, ensure_driver, …) is a recorder, so a watch socket
    that reached the attach/prompt machinery would show up in ``calls``."""

    def __init__(self, records: list | None = None) -> None:
        self.calls: list[str] = []
        self.queues: list[asyncio.Queue] = []
        self.records = records if records is not None else [
            SimpleNamespace(id="s-live", status="in_progress", kind=None),
            SimpleNamespace(id="s-ask", status="waiting_question", kind=None),
            SimpleNamespace(id="s-done", status="complete", kind=None),
            SimpleNamespace(id="s-arch", status="archived", kind=None),
            SimpleNamespace(id="s-drawer", status="running", kind="assistant"),
        ]

    async def subscribe_events(self) -> asyncio.Queue:
        self.calls.append("subscribe_events")
        q: asyncio.Queue = asyncio.Queue()
        self.queues.append(q)
        return q

    async def unsubscribe_events(self, q: asyncio.Queue) -> None:
        self.calls.append("unsubscribe_events")
        if q in self.queues:
            self.queues.remove(q)

    async def list_sessions(self, *, include_assistant: bool = False) -> list:
        self.calls.append("list_sessions")
        return [r for r in self.records
                if include_assistant or getattr(r, "kind", None) != "assistant"]

    def publish(self, event: dict) -> None:
        for q in list(self.queues):
            q.put_nowait(event)

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)

        async def _record(*_a, **_k):
            self.calls.append(name)
            return None
        return _record


def _client(env: dict | None = None) -> TestClient:
    with patch.dict(os.environ, env or _ENV):
        app = create_app()
    return TestClient(app)


def _bearer(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


def _bind(c: TestClient, fake: _FakeOrch) -> _FakeOrch:
    c.app.state.sessions = fake  # type: ignore[attr-defined]
    return fake


def _publish(c: TestClient, fake: _FakeOrch, event: dict) -> None:
    assert c.portal is not None
    c.portal.call(fake.publish, event)


def _refused_at_upgrade(c: TestClient, path: str, headers: dict) -> int | None:
    """The close code if the upgrade was refused BEFORE accept (require_ws_identity
    closed it), None if the socket was accepted. `__enter__` waits for the server's first
    ASGI message, so an accept returns normally and a pre-accept close raises."""
    try:
        with c.websocket_connect(path, headers=headers):
            return None
    except WebSocketDisconnect as exc:
        return exc.code


def _wait_until(pred, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def _no_open_watches() -> bool:
    return not device_watch._open_watches


@pytest.fixture(autouse=True)
def _reset_counter():
    device_watch._open_watches.clear()
    yield
    # Every exit path below (close, refusal, cap, revocation) must hand its slot back.
    assert _wait_until(_no_open_watches), device_watch._open_watches
    device_watch._open_watches.clear()


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------

def test_device_token_opens_watch_socket_and_gets_snapshot():
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            fake = _bind(c, _FakeOrch())
            tok = _mint_and_insert(c, "u@example.com", "device")
            with c.websocket_connect("/ws", headers=_bearer(tok)) as ws:
                snap = ws.receive_json()
            assert snap == {"type": "statusSnapshot", "sessions": [
                {"sessionId": "s-live", "status": "in_progress", "phase": "working"},
                {"sessionId": "s-ask", "status": "waiting_question", "phase": "needs_you"},
                {"sessionId": "s-done", "status": "complete", "phase": "finished"},
            ]}
            assert _wait_until(lambda: "unsubscribe_events" in fake.calls)
            assert set(fake.calls) == {"subscribe_events", "list_sessions",
                                       "unsubscribe_events"}


def test_watch_forwards_projected_status():
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            fake = _bind(c, _FakeOrch())
            tok = _mint_and_insert(c, "u@example.com", "device")
            with c.websocket_connect("/ws", headers=_bearer(tok)) as ws:
                ws.receive_json()  # snapshot
                _publish(c, fake, _FULL_STATUS)
                frame = ws.receive_json()
                assert frame == {"type": "status", "sessionId": "s-live",
                                 "status": "waiting_input", "phase": "needs_you",
                                 "updatedAt": "2026-12-02T10:00:00Z"}
                _publish(c, fake, {**_FULL_STATUS, "status": "in_progress"})
                assert ws.receive_json()["phase"] == "working"
                _publish(c, fake, {**_FULL_STATUS, "status": "idle"})
                assert ws.receive_json()["phase"] == "other"


def test_watch_forwards_attention_and_drops_other_lifecycle_frames():
    from server.sessions.push import attention_clear_frame, attention_frame
    attn = attention_frame("needs_input", "Session needs you", "Pick a schema",
                           url="/sessions/s-ask", session_id="s-ask", kind_fields=None)
    clear = attention_clear_frame("perm-1")
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            fake = _bind(c, _FakeOrch())
            tok = _mint_and_insert(c, "u@example.com", "device")
            with c.websocket_connect("/ws", headers=_bearer(tok)) as ws:
                ws.receive_json()  # snapshot
                _publish(c, fake, {"type": "rotated", "sessionId": "s-live",
                                   "from": "a", "to": "b"})
                _publish(c, fake, {"type": "updatePending", "sha": "abc"})
                _publish(c, fake, {"type": "sessionEnded", "sessionId": "s-live"})
                _publish(c, fake, attn)
                _publish(c, fake, clear)
                # The dropped frames were published FIRST on one FIFO, so if any were
                # forwarded it would arrive before the attention frame.
                assert ws.receive_json() == attn
                assert ws.receive_json() == clear


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("frame", [
    {"type": "prompt", "sessionId": "s-live", "text": "rm -rf /"},
    {"type": "attach", "sessionId": "s-live"},
    {"type": "permissionResponse", "sessionId": "s-live", "requestId": "r",
     "decision": "allow"},
])
def test_watch_closes_on_any_client_frame(frame):
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            fake = _bind(c, _FakeOrch())
            tok = _mint_and_insert(c, "u@example.com", "device")
            with c.websocket_connect("/ws", headers=_bearer(tok)) as ws:
                ws.receive_json()  # snapshot
                ws.send_text(json.dumps(frame))
                with pytest.raises(WebSocketDisconnect) as ei:
                    ws.receive_json()
                assert ei.value.code == 1008
            assert _wait_until(lambda: "unsubscribe_events" in fake.calls)
            assert set(fake.calls) == {"subscribe_events", "list_sessions",
                                       "unsubscribe_events"}, fake.calls


def test_watch_closes_on_binary_client_frame():
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            _bind(c, _FakeOrch())
            tok = _mint_and_insert(c, "u@example.com", "device")
            with c.websocket_connect("/ws", headers=_bearer(tok)) as ws:
                ws.receive_json()
                ws.send_bytes(b"\x00\x01")
                with pytest.raises(WebSocketDisconnect) as ei:
                    ws.receive_json()
                assert ei.value.code == 1008


def test_device_token_refused_on_ws_stt():
    for stt in ("false", "true"):
        env = {**_ENV, "VIBERPIT_ENABLE_STT": stt}
        with patch.dict(os.environ, env):
            with _client(env) as c:
                tok = _mint_and_insert(c, "u@example.com", "device")
                assert _refused_at_upgrade(c, "/ws/stt", _bearer(tok)) == 1008
                # The same token IS admitted on /ws — the refusal is the path, not
                # the token.
                _bind(c, _FakeOrch())
                assert _refused_at_upgrade(c, "/ws", _bearer(tok)) is None


def test_device_token_refused_when_device_tokens_disabled():
    env = {**_ENV, "VIBERPIT_DEVICE_TOKENS_ENABLED": "false"}
    with patch.dict(os.environ, env):
        with _client(env) as c:
            fake = _bind(c, _FakeOrch())
            tok = _mint_and_insert(c, "u@example.com", "device")
            assert _refused_at_upgrade(c, "/ws", _bearer(tok)) == 1008
            assert fake.calls == []


def test_revoked_or_expired_device_token_refused_at_upgrade():
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            fake = _bind(c, _FakeOrch())
            for kw in ({"revoked": True}, {"expires_in_s": -10}):
                tok = _mint_and_insert(c, "u@example.com", "device", **kw)
                assert _refused_at_upgrade(c, "/ws", _bearer(tok)) == 1008, kw
            from server.assistant.token import mint_user_token
            unknown = mint_user_token("u@example.com", "device", "never-inserted")
            assert _refused_at_upgrade(c, "/ws", _bearer(unknown)) == 1008
            assert fake.calls == []


def test_other_token_families_do_not_get_watch_mode():
    """read/display tokens stay refused on /ws; none of them falls through into the
    device family."""
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            fake = _bind(c, _FakeOrch())
            for scope in ("read", "display"):
                tok = _mint_and_insert(c, "u@example.com", scope)
                assert _refused_at_upgrade(c, "/ws", _bearer(tok)) == 1008, scope
            assert fake.calls == []


def test_revoked_token_closes_open_watch(monkeypatch):
    import server.bridge.ws as ws_mod
    monkeypatch.setattr(ws_mod, "serve_device_watch", functools.partial(
        device_watch.serve_device_watch, revalidate_s=0.05))
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            fake = _bind(c, _FakeOrch())
            body = c.post("/api/assistant/tokens",
                          json={"scope": "device", "label": "phone", "ttlDays": 7},
                          headers=_BROWSER).json()
            with c.websocket_connect("/ws", headers=_bearer(body["token"])) as ws:
                ws.receive_json()  # snapshot
                # Still open across several revalidations while the token is live.
                time.sleep(0.2)
                _publish(c, fake, _FULL_STATUS)
                assert ws.receive_json()["type"] == "status"
                assert c.delete(f"/api/assistant/tokens/{body['id']}",
                                headers=_BROWSER).status_code == 200
                with pytest.raises(WebSocketDisconnect) as ei:
                    ws.receive_json()
                assert ei.value.code == 1008
            assert _wait_until(lambda: "unsubscribe_events" in fake.calls)


def test_device_tokens_disabled_while_open_closes_watch(monkeypatch):
    import server.bridge.ws as ws_mod
    monkeypatch.setattr(ws_mod, "serve_device_watch", functools.partial(
        device_watch.serve_device_watch, revalidate_s=0.05))
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            _bind(c, _FakeOrch())
            tok = _mint_and_insert(c, "u@example.com", "device")
            with c.websocket_connect("/ws", headers=_bearer(tok)) as ws:
                ws.receive_json()
                # get_settings() re-reads the environment on every call; the
                # enclosing patch.dict restores it.
                os.environ["VIBERPIT_DEVICE_TOKENS_ENABLED"] = "false"
                with pytest.raises(WebSocketDisconnect) as ei:
                    ws.receive_json()
                assert ei.value.code == 1008


def test_third_watch_socket_for_same_token_refused():
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            fake = _bind(c, _FakeOrch())
            tok = _mint_and_insert(c, "u@example.com", "device")
            other = _mint_and_insert(c, "u@example.com", "device")
            with c.websocket_connect("/ws", headers=_bearer(tok)) as a, \
                    c.websocket_connect("/ws", headers=_bearer(tok)) as b:
                a.receive_json()
                b.receive_json()
                with c.websocket_connect("/ws", headers=_bearer(tok)) as third:
                    with pytest.raises(WebSocketDisconnect) as ei:
                        third.receive_json()
                    assert ei.value.code == 1013
                # The cap is per token: a different device token still opens.
                with c.websocket_connect("/ws", headers=_bearer(other)) as d:
                    assert d.receive_json()["type"] == "statusSnapshot"
                assert _wait_until(
                    lambda: device_watch._open_watches.get(_token_id(tok)) == 2)
            # Both closed: the slots come back, so a fresh socket is admitted again.
            assert _wait_until(_no_open_watches), device_watch._open_watches
            with c.websocket_connect("/ws", headers=_bearer(tok)) as again:
                assert again.receive_json()["type"] == "statusSnapshot"
            # The capped socket never subscribed: 4 admitted sockets, 4 subscriptions.
            assert _wait_until(lambda: fake.calls.count("unsubscribe_events") == 4)
            assert fake.calls.count("subscribe_events") == 4


def _token_id(tok: str) -> str:
    from server.assistant.token import verify_user_token
    claims = verify_user_token(tok, max_age_s=86400)
    assert claims is not None
    return claims.token_id


# ---------------------------------------------------------------------------
# Regression: the non-device paths are unchanged
# ---------------------------------------------------------------------------

def test_act_token_ws_path_unchanged():
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            fake = _bind(c, _FakeOrch())
            tok = _mint_and_insert(c, "u@example.com", "act")
            with c.websocket_connect("/ws", headers=_bearer(tok)) as ws:
                # The full browser socket: no snapshot, and lifecycle frames arrive
                # unprojected (every key, including the ones watch mode strips).
                assert _wait_until(lambda: fake.queues != [])
                _publish(c, fake, {"type": "rotated", "sessionId": "s-live"})
                _publish(c, fake, _FULL_STATUS)
                assert ws.receive_json() == {"type": "rotated", "sessionId": "s-live"}
                assert ws.receive_json() == _FULL_STATUS
            assert device_watch._open_watches == {}
            # Read and display scopes stay refused (covered above); act is not a watch.
            assert "list_sessions" not in fake.calls


def test_browser_ws_unchanged():
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            fake = _bind(c, _FakeOrch())
            with c.websocket_connect("/ws", headers=_BROWSER) as ws:
                assert _wait_until(lambda: fake.queues != [])
                _publish(c, fake, {"type": "updatePending", "sha": "abc"})
                _publish(c, fake, _FULL_STATUS)
                assert ws.receive_json() == {"type": "updatePending", "sha": "abc"}
                assert ws.receive_json() == _FULL_STATUS
            assert "list_sessions" not in fake.calls


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def test_native_app_voice_watch_flag():
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            body = c.get("/api/config", headers=_BROWSER).json()
            assert body["nativeApp"]["voiceWatch"] is True


# ---------------------------------------------------------------------------
# Snapshot failures stay quiet (no unhandled ASGI exception → no auto-error issue)
# ---------------------------------------------------------------------------

class _FailingListOrch(_FakeOrch):
    def __init__(self, exc: Exception) -> None:
        super().__init__()
        self.exc = exc

    async def list_sessions(self, *, include_assistant: bool = False) -> list:
        self.calls.append("list_sessions")
        raise self.exc


def _device_watch_warnings(caplog: pytest.LogCaptureFixture) -> list:
    """WARNING+ records from the device-watch path (``server.bridge.*``: the ``/ws`` endpoint and
    ``device_watch``) — the code under test.

    Not every logger: a stray SQLite connection from an earlier test's app can be garbage-collected
    on this thread mid-capture, and SQLAlchemy's SingletonThreadPool logs that cross-thread close at
    ERROR (#3658); app startup also warns about host state (e.g. no Chromium on PATH). Neither is
    the daemon-blip path this guards.
    """
    return [r for r in caplog.records
            if r.levelno >= 30 and r.name.startswith("server.bridge.")]


@pytest.mark.parametrize("exc, code", [
    (DaemonError("RuntimeError", "boom"), 1011),
    (DaemonUnavailable("down"), 1013),
])
def test_snapshot_daemon_failure_closes_quietly(exc, code, caplog):
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            fake = _bind(c, _FailingListOrch(exc))
            tok = _mint_and_insert(c, "u@example.com", "device")
            with caplog.at_level("DEBUG"):
                with c.websocket_connect("/ws", headers=_bearer(tok)) as ws:
                    with pytest.raises(WebSocketDisconnect) as ei:
                        ws.receive_json()
                    assert ei.value.code == code
                assert _wait_until(lambda: "unsubscribe_events" in fake.calls)
    # WARNING files an auto-error issue: a daemon blip on a phone socket must not.
    noisy = _device_watch_warnings(caplog)
    assert not noisy, [(r.name, r.levelname, r.getMessage()) for r in noisy]


class _SendFailsSocket:
    """A peer that left before the snapshot could be written."""

    def __init__(self, exc: BaseException) -> None:
        self.state = SimpleNamespace(device_token_id="tid-gone")
        self.exc = exc
        self.closed: list[int] = []
        from starlette.websockets import WebSocketState
        self.client_state = WebSocketState.CONNECTED
        self.application_state = WebSocketState.CONNECTED

    async def send_text(self, _data: str) -> None:
        raise self.exc

    async def close(self, code: int = 1000) -> None:
        self.closed.append(code)


@pytest.mark.parametrize("exc", [WebSocketDisconnect(code=1006),
                                 RuntimeError("Cannot call send once a close message "
                                              "has been sent.")])
def test_snapshot_send_to_departed_peer_returns_quietly(exc, caplog):
    fake = _FakeOrch()
    sock = _SendFailsSocket(exc)
    with caplog.at_level("DEBUG"):
        asyncio.run(device_watch.serve_device_watch(sock, fake, token="unused"))  # type: ignore[arg-type]
    assert sock.closed == []
    assert fake.calls == ["subscribe_events", "list_sessions", "unsubscribe_events"]
    assert "tid-gone" not in device_watch._open_watches
    assert not _device_watch_warnings(caplog)
