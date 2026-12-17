"""The ``sendQueuedNow`` frame — the queued card's "Send now" button.

It reaches ``orchestrator.send_queued_now`` on the session's chain, and a
refusal (a stale index: the queue already ran or shifted) surfaces as the same
``QUEUED_NOT_FOUND`` error frame ``cancelQueued`` answers with, logged at INFO.
"""
from __future__ import annotations

import json
import logging

from server.tests.test_ws import _IDENTITY_HEADERS, _drain_events, ws_env  # noqa: F401


def test_send_queued_now_reaches_the_orchestrator(ws_env):  # noqa: F811 — pytest fixture
    _app, orch, client = ws_env([])
    session = client.portal.call(
        lambda: orch.create_session("test-send-queued-now", identity="wstest@example.com")
    )
    session_id = session.id
    calls: list[tuple[str, int]] = []

    async def fake(sid, index):
        calls.append((sid, index))
        return True
    orch.send_queued_now = fake  # type: ignore[method-assign]

    with client.websocket_connect("/ws", headers=_IDENTITY_HEADERS) as ws:
        ws.send_text(json.dumps({"type": "attach", "sessionId": session_id}))
        _drain_events(ws, until_type="replayComplete")
        ws.send_text(json.dumps({"type": "sendQueuedNow", "sessionId": session_id, "index": 2}))
        # A cancel with a stale index answers with an error frame: once it arrives the
        # chain has run the frame before it.
        ws.send_text(json.dumps({"type": "cancelQueued", "sessionId": session_id, "index": 9}))
        _drain_events(ws, until=lambda e: e.get("type") == "error", timeout=5.0)

    client.portal.call(orch.close_session, session_id)
    assert calls == [(session_id, 2)]


def test_rejected_send_queued_now_surfaces_an_error_frame_at_info(ws_env, caplog):  # noqa: F811
    _app, orch, client = ws_env([])
    session = client.portal.call(
        lambda: orch.create_session("test-send-queued-now-stale", identity="wstest@example.com")
    )
    session_id = session.id

    with caplog.at_level(logging.INFO, logger="server.bridge.ws"):
        with client.websocket_connect("/ws", headers=_IDENTITY_HEADERS) as ws:
            ws.send_text(json.dumps({"type": "attach", "sessionId": session_id}))
            _drain_events(ws, until_type="replayComplete")
            # Nothing is queued, so any index is stale.
            ws.send_text(json.dumps({"type": "sendQueuedNow", "sessionId": session_id,
                                     "index": 0}))
            events = _drain_events(ws, until=lambda e: e.get("type") == "error", timeout=5.0)

    client.portal.call(orch.close_session, session_id)
    err = next((e for e in events if e.get("type") == "error"), None)
    assert err is not None, f"no error frame in {[e.get('type') for e in events]}"
    assert err.get("code") == "QUEUED_NOT_FOUND"
    assert err.get("sessionId") == session_id
    rejected = [r for r in caplog.records if "ws.send_queued_now rejected" in r.message]
    assert rejected and all(r.levelno == logging.INFO for r in rejected)


def test_a_non_integer_index_is_ignored(ws_env):  # noqa: F811 — pytest fixture
    _app, orch, client = ws_env([])
    session = client.portal.call(
        lambda: orch.create_session("test-send-queued-now-bad", identity="wstest@example.com")
    )
    session_id = session.id
    calls: list = []

    async def fake(sid, index):
        calls.append(index)
        return True
    orch.send_queued_now = fake  # type: ignore[method-assign]

    with client.websocket_connect("/ws", headers=_IDENTITY_HEADERS) as ws:
        ws.send_text(json.dumps({"type": "attach", "sessionId": session_id}))
        _drain_events(ws, until_type="replayComplete")
        for bad in (True, "1", None):
            ws.send_text(json.dumps({"type": "sendQueuedNow", "sessionId": session_id,
                                     "index": bad}))
        ws.send_text(json.dumps({"type": "cancelQueued", "sessionId": session_id, "index": 9}))
        _drain_events(ws, until=lambda e: e.get("type") == "error", timeout=5.0)

    client.portal.call(orch.close_session, session_id)
    assert calls == []
