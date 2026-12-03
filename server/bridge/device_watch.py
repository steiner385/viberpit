"""Read-only device watch mode of ``/ws`` (Android plan 3, Task 3).

The Android shell's background ``device``-scope ``ccas2:`` token opens ``/ws`` to follow
session progress hands-free (the voice loop's live status and attention cues).
``require_ws_identity`` admits that token on ``/ws`` only and marks the socket
``device_watch``; ``ws_endpoint`` then hands it here straight after ``accept()``,
before any attach/prompt machinery exists.

Why a credential gaining a socket is safe here (constitution IV):

- **Read-only.** The socket never reads a client frame as a command: ANY data frame,
  text or binary, closes it with 1008. There is no attach, prompt, permission answer,
  question answer or input path to reach, because none of it is built for this socket.
- **A strict subset of the browser socket.** It sends a status snapshot (the same
  ``list_sessions`` the token's identity could already read through the browser, minus
  archived and assistant sessions) and then only two lifecycle frame types the browser
  socket already forwards to the same identity: ``status``, projected down to
  ``{type, sessionId, status, phase, updatedAt}`` (no hand-back text, pause reasons or
  other detail), and ``attention``, which is the Web Push payload this device already
  receives (``server/sessions/push.py:attention_frame``; never a tool input). Every
  other lifecycle frame is dropped. Frames go through ``redact_event`` like the
  browser's.
- **Revalidation.** A long-lived socket would otherwise outlive the credential that
  opened it. Every ``revalidate_s`` the token is re-checked with the same
  ``_validate_user_token(family="device")`` call the upgrade made (signature, DB row,
  revocation, expiry, and the ``device_tokens_enabled`` kill switch); any failure, or
  an error while checking (fail closed), closes the socket.
- **Connection cap.** At most ``DEVICE_WATCH_MAX_PER_TOKEN`` concurrent watch sockets
  per token id; the next is closed with 1013. A process-local counter is enough: one
  edge serves ``/ws``. The slot is returned in a ``finally`` on every exit path.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect

from server.aio import cancel_and_reap
from server.audit import redact_event
from server.auth.middleware import _validate_user_token
from server.ipc.client import DaemonError, DaemonUnavailable
from server.sessions.status import status_phase
from server.sessions.types import is_assistant

log = logging.getLogger(__name__)

DEVICE_WATCH_MAX_PER_TOKEN = 2
DEVICE_WATCH_REVALIDATE_S = 60.0

# Policy-violation close (a client frame, or a credential that stopped validating) and
# try-again-later (cap reached, daemon unavailable).
_CLOSE_POLICY = 1008
_CLOSE_TRY_LATER = 1013
_CLOSE_INTERNAL = 1011

# token id → open watch sockets in this process.
_open_watches: dict[str, int] = {}


def _status_entry(session_id: Any, status: Any) -> dict:
    return {"sessionId": session_id, "status": status,
            "phase": status_phase(status) if isinstance(status, str) else "other"}


def project_watch_frame(event: dict) -> dict | None:
    """The watch-socket form of one lifecycle-bus event, or None to drop it."""
    kind = event.get("type")
    if kind == "status":
        return redact_event({"type": "status",
                             **_status_entry(event.get("sessionId"), event.get("status")),
                             "updatedAt": event.get("updatedAt")})
    if kind == "attention":
        return redact_event(event)
    return None


async def _snapshot(orchestrator) -> dict:
    # The same call `GET /api/sessions` makes, so the fleet/remote orchestrator works.
    records = await orchestrator.list_sessions()
    return {"type": "statusSnapshot", "sessions": [
        _status_entry(r.id, r.status) for r in records
        # is_assistant: defence in depth — list_sessions() already excludes them by default.
        if not is_assistant(r) and r.status != "archived"]}


async def serve_device_watch(websocket: WebSocket, orchestrator, *, token: str,
                             revalidate_s: float = DEVICE_WATCH_REVALIDATE_S) -> None:
    """Serve one accepted watch socket until it closes. Never raises for a peer that
    went away; closes the socket itself on every server-side exit."""
    from server.bridge.ws import _close_once  # noqa: PLC0415 - ws imports this module

    token_id: str = websocket.state.device_token_id
    _open_watches[token_id] = _open_watches.get(token_id, 0) + 1
    try:
        if _open_watches[token_id] > DEVICE_WATCH_MAX_PER_TOKEN:
            log.info("ws.device_watch: connection cap reached for a device token")
            await _close_once(websocket, _CLOSE_TRY_LATER)
            return
        code = await _serve(websocket, orchestrator, token=token, revalidate_s=revalidate_s)
        if code is not None:
            await _close_once(websocket, code)
    finally:
        remaining = _open_watches.get(token_id, 1) - 1
        if remaining > 0:
            _open_watches[token_id] = remaining
        else:
            _open_watches.pop(token_id, None)


async def _serve(websocket: WebSocket, orchestrator, *, token: str,
                 revalidate_s: float) -> int | None:
    """Run the watch loop; return the close code to send, or None if the peer left."""
    try:
        # Subscribe BEFORE the snapshot so no status change falls between the two.
        event_q = await orchestrator.subscribe_events()
    except DaemonUnavailable:
        log.info("ws.device_watch: session daemon unavailable")
        return _CLOSE_TRY_LATER
    tasks: list[asyncio.Task] = []
    try:
        try:
            snapshot = await _snapshot(orchestrator)
        except DaemonUnavailable:
            log.info("ws.device_watch: session daemon unavailable")
            return _CLOSE_TRY_LATER
        except DaemonError as err:
            # INFO, as ws.py logs a daemon RPC failure: WARNING would auto-file an issue
            # for a blip the phone simply reconnects through.
            log.info("ws.device_watch: snapshot failed (%s)", err.err_type)
            return _CLOSE_INTERNAL
        try:
            await websocket.send_text(json.dumps(snapshot))
        except (WebSocketDisconnect, RuntimeError):
            # The peer left before the snapshot landed; nothing to close.
            return None

        async def _forward() -> int | None:
            while True:
                frame = project_watch_frame(await event_q.get())
                if frame is not None:
                    await websocket.send_text(json.dumps(frame))

        async def _refuse_input() -> int | None:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                return None
            return _CLOSE_POLICY

        async def _revalidate() -> int | None:
            while True:
                await asyncio.sleep(revalidate_s)
                if await _validate_user_token(token, family="device") is None:
                    log.info("ws.device_watch: device token no longer valid; closing")
                    return _CLOSE_POLICY

        tasks = [asyncio.create_task(_forward(), name="ws-device-watch-forward"),
                 asyncio.create_task(_refuse_input(), name="ws-device-watch-input"),
                 asyncio.create_task(_revalidate(), name="ws-device-watch-revalidate")]
        done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finished = done.pop()
        exc = finished.exception()
        if exc is None:
            return finished.result()
        if finished.get_name() == "ws-device-watch-revalidate":
            # Fail closed: a credential that cannot be checked is not trusted.
            log.info("ws.device_watch: revalidation failed; closing", exc_info=exc)
            return _CLOSE_POLICY
        # A send/receive on a socket the peer already dropped ends the watch.
        log.debug("ws.device_watch: %s ended", finished.get_name(), exc_info=exc)
        return _CLOSE_INTERNAL
    finally:
        try:
            for task in tasks:
                await cancel_and_reap(task, phase=task.get_name(), timeout=5.0)
        finally:
            # The one step that must always happen: a leaked subscriber queue grows
            # without bound on the orchestrator.
            await orchestrator.unsubscribe_events(event_q)
