"""Daemon RPCs that carry attachment bytes between the edge and this host.

The edge PUSHES a verified blob with ``attachment_put`` before a prompt runs on this daemon
(a worker has no shared attachments directory), and PULLS a worker-ingested artifact with
``attachment_bytes`` when serving it. Both are content-addressed: the path is always
``storage_path(sha256, media_type)`` built only from a validated hash and a known media type.

A refusal is an :class:`~server.sessions.attachments.AttachmentRefused` raised out of the
handler; ``daemon.py`` encodes it as an RPC error whose ``type`` is the class name and whose
``data`` is its ``error_data`` (``{"code": ...}``). Bytes are never logged.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import logging

from fastapi import FastAPI

from server.ipc.daemon import register_rpc
from server.sessions import attachments as att

log = logging.getLogger(__name__)


def _put_blocking(data: bytes, media_type: str, sha: str) -> bool:
    """Write the blob; True only when the file did not exist before this call."""
    existed = att.storage_path(sha, media_type).exists()
    att.write_content(data, media_type, sha256=sha)
    return not existed


def _read_blocking(sha: str, media_type: str) -> bytes | None:
    path = att.storage_path(sha, media_type)
    try:
        if path.stat().st_size > att.MAX_BYTES:
            return None
        return path.read_bytes()
    except FileNotFoundError:
        return None


def register_attachments(app: FastAPI) -> None:
    async def attachment_put(p: dict) -> dict:
        sha = str(p.get("sha256", ""))
        media_type = str(p.get("media_type", ""))
        try:
            try:
                data = base64.b64decode(str(p.get("data_b64", "")), validate=True)
            except (binascii.Error, ValueError):
                raise att.AttachmentRefused("attachment_bad_name") from None
            att.verify_blob(data, media_type, sha)
        except att.AttachmentRefused as exc:
            log.info("attachments.put refused sha=%s code=%s", sha[:64], exc.code)
            raise
        stored = await asyncio.to_thread(_put_blocking, data, media_type, sha)
        return {"stored": stored}

    async def attachment_bytes(p: dict) -> dict | None:
        sha = p.get("sha256")
        media_type = p.get("media_type")
        if not (isinstance(sha, str) and att.is_sha256(sha)
                and isinstance(media_type, str) and media_type in att._EXT):
            raise att.AttachmentRefused("attachment_bad_name")
        data = await asyncio.to_thread(_read_blocking, sha, media_type)
        if data is None:
            return None
        return {"data_b64": base64.b64encode(data).decode("ascii")}

    register_rpc(app, "attachment_put", attachment_put)
    register_rpc(app, "attachment_bytes", attachment_bytes)
