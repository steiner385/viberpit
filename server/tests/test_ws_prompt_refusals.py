"""A prompt whose attachment could not reach the session host is refused with a reason.

In fleet mode ``FleetOrchestrator.send_prompt`` pushes the prompt's attachments to the
owning worker before anything is sent; a failed push raises ``AttachmentUnreachable``
(attachments-over-rpc design, owner decision 2026-12-08). The bridge answers with the
established "NOT delivered" ``promptRejected`` frame carrying ``ATTACHMENT_UNREACHABLE``,
the user-facing sentence (filename and host, never the id or hash) and the push's
``reason`` — at INFO, because ``push_attachments`` already logged the one WARNING.
Unlike ``SESSION_MOVING`` this is not a hold the browser should retry on its own: the
files will not appear on the host by themselves.
"""
from __future__ import annotations

import json
import logging

from server.sessions.attachment_transport import AttachmentUnreachable
from server.tests.test_ws import _IDENTITY_HEADERS, _drain_events
from server.tests.test_ws import ws_env as ws_env  # noqa: F401 — fixture lives in test_ws


def _attach(ws, session_id):
    ws.send_text(json.dumps({"type": "attach", "sessionId": session_id}))
    _drain_events(ws, until_type="replayComplete")


def _unreachable(**overrides):
    kw = dict(reason="unsupported_daemon", attachment_id="a1", host="rocky",
              filename="shot.png")
    kw.update(overrides)

    async def _raise(*_a, **_k):
        raise AttachmentUnreachable(**kw)
    return _raise


def _bridge_warnings(caplog):
    return [r for r in caplog.records
            if r.name.startswith("server.bridge") and r.levelno >= logging.WARNING]


def _is_rejected(e):
    return e.get("type") == "promptRejected"


def test_prompt_with_unreachable_attachment_is_rejected_with_the_reason(ws_env, caplog):
    """The send_prompt site: the session is live, the push fails before the send."""
    _app, orch, client = ws_env([])
    sid = client.portal.call(orch.create_session, "attacher").id
    with client.websocket_connect("/ws", headers=_IDENTITY_HEADERS) as ws:
        _attach(ws, sid)
        orch.send_prompt = _unreachable()  # type: ignore[method-assign]
        caplog.set_level(logging.INFO)
        ws.send_text(json.dumps({"type": "prompt", "sessionId": sid,
                                 "text": "look at this", "attachmentIds": ["a1"]}))
        events = _drain_events(ws, until=_is_rejected)
        # The socket survived the refusal: it still answers.
        ws.send_text(json.dumps({"type": "nope"}))
        after = _drain_events(ws, until=lambda e: e.get("code") == "UNKNOWN_TYPE")
    rejected = [e for e in events if _is_rejected(e)]
    assert len(rejected) == 1, [e.get("type") for e in events]
    frame = rejected[0]
    assert frame["reason"] == "ATTACHMENT_UNREACHABLE"
    assert frame["sessionId"] == sid
    assert frame["text"] == "look at this"
    assert frame["attachmentIds"] == ["a1"]
    assert frame["attachmentReason"] == "unsupported_daemon"
    assert "shot.png" in frame["message"] and "rocky" in frame["message"]
    assert "a1" not in frame["message"]       # filename and host only, never the id
    # Nothing else claims or contradicts delivery: no delivered/failed ack, no error banner.
    acks = [e for e in events if e.get("type") == "promptAck"]
    assert all(e["stage"] in ("received", "resuming") for e in acks), acks
    assert not [e for e in events if e.get("type") == "error"]
    assert any(e.get("code") == "UNKNOWN_TYPE" for e in after)
    # push_attachments already logged the WARNING; the bridge adds no second one and
    # never the chain's log.exception (an auto-filed issue).
    assert not _bridge_warnings(caplog)
    assert not [r for r in caplog.records if "ws.work failed" in r.getMessage()]


def test_retried_send_meeting_an_unreachable_attachment_is_rejected(ws_env, caplog):
    """The retry site: the first send answers no_driver, the rebuild succeeds, and the
    retried send fails its push."""
    _app, orch, client = ws_env([])
    sid = client.portal.call(orch.create_session, "attacher").id
    calls: list[int] = []
    unreachable = _unreachable(reason="transport", filename="diagram.jpg", host="dobby")

    async def first_no_driver_then_unreachable(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            return "no_driver"
        await unreachable(*a, **k)

    with client.websocket_connect("/ws", headers=_IDENTITY_HEADERS) as ws:
        _attach(ws, sid)
        orch.send_prompt = first_no_driver_then_unreachable  # type: ignore[method-assign]
        caplog.set_level(logging.INFO)
        ws.send_text(json.dumps({"type": "prompt", "sessionId": sid, "text": "again",
                                 "attachmentIds": ["a2"]}))
        events = _drain_events(ws, until=_is_rejected)
    rejected = [e for e in events if _is_rejected(e)]
    assert len(calls) == 2
    assert len(rejected) == 1
    assert rejected[0]["reason"] == "ATTACHMENT_UNREACHABLE"
    assert rejected[0]["attachmentReason"] == "transport"
    assert "diagram.jpg" in rejected[0]["message"] and "dobby" in rejected[0]["message"]
    assert not _bridge_warnings(caplog)
