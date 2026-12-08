"""Edge-side attachment transport to and from session-host daemons.

The edge owns the uploaded bytes; a session on another host needs them on that
host's disk before the turn is sent. ``push_attachments`` copies each over the
daemon RPC (once per host per TTL), ``pull_attachment`` fetches bytes back from
whichever daemon has them, verified against the content hash. Neither logs content.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import time

from sqlalchemy import select

from server.db import db_session
from server.db.models import Attachment
from server.ipc.client import DaemonError
from server.obs.logdedupe import LogThrottle, log_throttled
from server.sessions.attachments import (
    MAX_PER_MESSAGE,
    AttachmentRefused,
    storage_path,
    verify_blob,
)

log = logging.getLogger(__name__)

PUSH_TTL_S = 86400.0
PUSH_CACHE_MAX = 4096


class AttachmentUnreachable(Exception):
    """An attachment could not be delivered to the session host."""

    code = "attachment_unreachable"

    def __init__(self, *, reason: str, attachment_id: str, host: str, filename: str) -> None:
        super().__init__(f"attachment {filename} could not reach the session host {host}")
        self.reason = reason
        self.attachment_id = attachment_id
        self.host = host
        self.filename = filename


class PushLedger:
    """Remembers which (host, sha) pairs were pushed recently; TTL plus size cap."""

    def __init__(self) -> None:
        # dict preserves insertion order, so the first key is the oldest mark.
        self._marks: dict[tuple[str, str], float] = {}

    def seen(self, host: str, sha: str, now: float) -> bool:
        at = self._marks.get((host, sha))
        if at is None:
            return False
        if now - at >= PUSH_TTL_S:
            del self._marks[(host, sha)]
            return False
        return True

    def mark(self, host: str, sha: str, now: float) -> None:
        self._marks.pop((host, sha), None)
        self._marks[(host, sha)] = now
        while len(self._marks) > PUSH_CACHE_MAX:
            del self._marks[next(iter(self._marks))]

    def forget_host(self, host: str) -> None:
        for key in [k for k in self._marks if k[0] == host]:
            del self._marks[key]


def _read_b64(path) -> tuple[int, str] | None:
    """(byte count, base64 text) of the file, or None when it cannot be read."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return len(data), base64.b64encode(data).decode("ascii")


async def push_attachments(
    target, host: str, ids: list[str], *, ledger: PushLedger, primary: str,
    log_throttle: LogThrottle,
) -> None:
    """Ensure each attachment in ``ids`` is on ``host``'s disk, or raise AttachmentUnreachable."""
    if host == primary or not ids:
        return
    async with db_session() as db:
        rows = list((await db.execute(
            select(Attachment).where(Attachment.id.in_(ids[:MAX_PER_MESSAGE])))).scalars())
    for row in rows:
        if ledger.seen(host, row.sha256, time.monotonic()):
            continue

        def fail(reason: str, row=row) -> AttachmentUnreachable:
            # A standing failure (a queued row re-pushed every drain tick) is one condition:
            # WARN once per window, DEBUG for the repeats.
            log_throttled(log, log_throttle, f"push_failed:{host}:{row.id}", logging.WARNING,
                          "attachments.push_failed host=%s id=%s reason=%s", host, row.id, reason)
            return AttachmentUnreachable(
                reason=reason, attachment_id=row.id, host=host, filename=row.filename)

        loaded = await asyncio.to_thread(_read_b64, storage_path(row.sha256, row.media_type))
        if loaded is None:
            raise fail("no_local_file")
        size, data_b64 = loaded
        try:
            await target.attachment_put(
                "", sha256=row.sha256, media_type=row.media_type, data_b64=data_b64)
        except AttachmentRefused as exc:
            raise fail(f"put_refused:{exc.code}") from exc
        except DaemonError as exc:
            if exc.err_type == "UnknownMethod":
                log_throttled(log, log_throttle, f"push_unsupported:{host}", logging.WARNING,
                              "attachments.push_unsupported host=%s", host)
                raise fail("unsupported_daemon") from exc
            raise fail("transport") from exc
        except Exception as exc:  # DaemonUnavailable or anything untyped: never escape raw
            raise fail("transport") from exc
        ledger.mark(host, row.sha256, time.monotonic())
        log.info("attachments.pushed host=%s id=%s bytes=%d", host, row.id, size)


async def pull_attachment(
    targets: list[tuple[str, object]], *, sha256: str, media_type: str,
) -> bytes | None:
    """First verified copy of the blob from any ``(host, orchestrator)``, else None."""
    for host, orch in targets:
        reason = "none"
        try:
            res = await orch.attachment_bytes("", sha256=sha256, media_type=media_type)  # type: ignore[attr-defined]
        except DaemonError as exc:
            reason = "unsupported_daemon" if exc.err_type == "UnknownMethod" else "transport"
            res = None
        except Exception:  # DaemonUnavailable or anything untyped: try the next host
            reason, res = "transport", None
        if res:
            try:
                data = base64.b64decode(res["data_b64"], validate=True)
                verify_blob(data, media_type, sha256)
            except (AttachmentRefused, KeyError, TypeError, binascii.Error):
                reason = "corrupt"
            else:
                log.info("attachments.pulled host=%s sha=%s bytes=%d", host, sha256, len(data))
                return data
        log.log(logging.WARNING if reason == "corrupt" else logging.INFO,
                "attachments.pull_failed host=%s sha=%s reason=%s", host, sha256, reason)
    return None
