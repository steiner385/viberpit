"""File attachments — pure helpers plus async DB/file lifecycle.

Canonical implementation unifying the two prior parallel ones:

  * Persistence + lifecycle (DB ``Attachment`` rows, session/turn binding, orphan
    sweep, dedup-aware deletion) — the genuine superset capability.
  * Content-addressed-by-sha256 on-disk storage with dedup — the same image bytes
    uploaded twice reuse one on-disk file and (where possible) one row.

The DB row ``id`` (UUID) is the public API handle; on disk the bytes live at
``attachments_dir()/{sha256}.{ext}``. Because multiple rows can share one sha file
(dedup), every unlink path is reference-aware: a file is only removed once no
remaining ``Attachment`` row references its sha.

Cross-host transport: bytes that arrive over the daemon RPC are untrusted. They go
through ``verify_blob`` (size, declared type vs magic bytes, sha256) before any file
is written under a name derived from them. A worker's local attachment files are only
a cache of the edge's rows, so ``sweep_unreferenced_files`` removes aged files that no
``Attachment`` row references.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select

from viberpit import paths
from server.db.models import Attachment

log = logging.getLogger(__name__)

# Per-message limits (confirmed product decision): 10 MB / 5 attachments per message.
MAX_BYTES = 10 * 1024 * 1024
MAX_PER_MESSAGE = 5

# Supported types → on-disk extension.
_EXT = {
    "image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif",
    "application/pdf": "pdf",
    "text/plain": "txt", "text/csv": "csv", "application/json": "json",
    "application/zip": "zip",
}

#: The image subset the transcript renders inline (artifact cards, tool results, and
#: the WS redactor's image exemption).
IMAGE_MEDIA_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})

# Types with no reliable magic bytes — accepted solely on declared Content-Type.
_DECLARED_ONLY = frozenset({"text/plain", "text/csv", "application/json"})


def sniff_media_type(head: bytes) -> str | None:
    """Detect type from leading magic bytes. Returns a media type or None.

    Never trusts the declared/Content-Type — the API layer additionally rejects an
    upload whose declared type disagrees with what we sniff (type-confusion defense).
    Text-family types have no magic bytes; they use _DECLARED_ONLY instead.
    """
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"GIF87a") or head.startswith(b"GIF89a"):
        return "image/gif"
    if len(head) >= 12 and head[0:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"%PDF-"):
        return "application/pdf"
    if head.startswith(b"PK\x03\x04"):
        return "application/zip"
    return None


class AttachmentRefused(Exception):
    """Received attachment bytes failed verification. ``code`` is a stable wire code;
    ``error_data`` is what the daemon RPC layer puts on the error envelope."""

    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.error_data = {"code": code}


_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def is_sha256(value: str) -> bool:
    """True for exactly 64 lowercase hex characters."""
    return isinstance(value, str) and _SHA256_RE.fullmatch(value) is not None


def verify_blob(data: bytes, media_type: str, sha256: str) -> None:
    """Refuse (``AttachmentRefused``) bytes whose size, type or hash do not check out."""
    if len(data) > MAX_BYTES:
        raise AttachmentRefused("attachment_too_large")
    if media_type not in _EXT or not is_sha256(sha256):
        raise AttachmentRefused("attachment_bad_name")
    if media_type not in _DECLARED_ONLY and sniff_media_type(data[:16]) != media_type:
        raise AttachmentRefused("attachment_type_mismatch")
    if hashlib.sha256(data).hexdigest() != sha256:
        raise AttachmentRefused("attachment_sha_mismatch")


def ext_for(media_type: str) -> str:
    return _EXT.get(media_type, "bin")


def storage_path(sha256: str, media_type: str):
    """Content-addressed on-disk path for an attachment's bytes."""
    return paths.attachments_dir() / f"{sha256}.{ext_for(media_type)}"


def write_content(data: bytes, media_type: str, *, sha256: str | None = None) -> tuple[str, Path]:
    """THE content-addressed write: put ``data`` at ``storage_path(sha, media_type)``
    unless it is already there. Returns ``(sha256, path)``.

    Shared by the upload route (both its dedup and fresh branches) and the
    `share_artifact` image ingest, which runs in the daemon that owns the session —
    on a worker host the attachments dir is the sshfs-shared account root, so a file
    written here is the file the edge serves. Idempotent: identical bytes never
    rewrite the file, which is what keeps dedup reference-aware unlink honest.
    """
    sha = sha256 or hashlib.sha256(data).hexdigest()
    path = storage_path(sha, media_type)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        # Write-then-rename: the serve route checks ``path.exists()`` and streams the
        # file, and the fleet pull lands a copy on a host that may be serving the same
        # sha concurrently — an in-place write would let a reader see a truncated
        # file. rename() is atomic within the directory; a loser of the race just
        # replaces identical bytes.
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
    return sha, path


async def store_attachment(db, data: bytes, media_type: str, *, session_id: str,
                           identity: str, filename: str,
                           attachment_id: str | None = None) -> Attachment:
    """Persist session-owned bytes using the canonical store; optional stable id
    makes repeated native-history materialization idempotent, including races.
    """
    import asyncio
    from sqlalchemy.exc import IntegrityError

    sha, _ = await asyncio.to_thread(write_content, data, media_type)
    row = Attachment(session_id=session_id, media_type=media_type, filename=filename,
                     byte_size=len(data), sha256=sha, uploaded_by=identity)
    if attachment_id is not None:
        row.id = attachment_id
    try:
        async with db.begin_nested():
            db.add(row)
            await db.flush()
    except IntegrityError:
        if attachment_id is None:
            raise
        existing = await db.get(Attachment, attachment_id)
        if existing is None:
            raise
        return existing
    return row


def image_block(media_type: str, data_b64: str) -> dict:
    """Anthropic image content block."""
    return {"type": "image",
            "source": {"type": "base64", "media_type": media_type, "data": data_b64}}


async def resolve_and_bind(db, session_id, turn_id, ids) -> list[dict]:
    """Bind up to MAX_PER_MESSAGE attachments to a session+turn; return descriptors.

    Unknown ids are skipped (the cap is applied to the provided list before lookup).
    Each descriptor carries the content-addressed on-disk ``path`` plus the serve
    ``url`` (``/api/attachments/{id}``) the live UserMessage echoes for rendering.
    """
    out: list[dict] = []
    for aid in list(ids)[:MAX_PER_MESSAGE]:
        row = (await db.execute(
            select(Attachment).where(Attachment.id == aid)
        )).scalars().first()
        if row is None:
            continue
        row.session_id = session_id
        row.turn_id = turn_id
        out.append({
            "id": row.id,
            "mime": row.media_type,
            "name": row.filename,
            "path": str(storage_path(row.sha256, row.media_type)),
            "url": f"/api/attachments/{row.id}",
        })
    return out


async def _unlink_if_unreferenced(db, sha256: str, media_type: str) -> None:
    """Remove the on-disk sha file only when no Attachment row still references it.

    Dedup means one file can back several rows; deleting one session's row must not
    pull a file still referenced by another. Call AFTER deleting the row(s) being
    removed (or excluding them from the count).
    """
    remaining = (await db.execute(
        select(Attachment.id).where(Attachment.sha256 == sha256).limit(1)
    )).first()
    if remaining is not None:
        return
    p = storage_path(sha256, media_type)
    try:
        p.unlink(missing_ok=True)
    except OSError:
        pass


async def sweep_orphans(db, older_than_seconds: int = 86400) -> int:
    """Delete unbound (session_id IS NULL) attachments older than cutoff.

    Returns the number of rows removed. File unlink is dedup-aware.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=older_than_seconds)
    rows = (await db.execute(
        select(Attachment).where(
            Attachment.session_id.is_(None), Attachment.created_at < cutoff)
    )).scalars().all()
    for row in rows:
        sha, mt = row.sha256, row.media_type
        await db.delete(row)
        await db.flush()
        await _unlink_if_unreferenced(db, sha, mt)
    return len(rows)


async def delete_for_session(db, session_id) -> int:
    """Unlink files and delete Attachment rows for a session; returns count deleted.

    Dedup-aware: an on-disk sha file referenced by another session's row is NOT
    removed.
    """
    rows = (await db.execute(
        select(Attachment).where(Attachment.session_id == session_id)
    )).scalars().all()
    for row in rows:
        sha, mt = row.sha256, row.media_type
        await db.delete(row)
        await db.flush()
        await _unlink_if_unreferenced(db, sha, mt)
    return len(rows)


async def sweep_unreferenced_files(db, *, older_than_seconds: int = 86400,
                                   now: float | None = None) -> int:
    """Unlink content-addressed files older than the cutoff that no row references.

    Only ``<sha256>.<ext>`` names with a known extension are considered; anything else
    in the directory is left alone. Returns the number of files removed.
    """
    d = paths.attachments_dir()
    cutoff = (time.time() if now is None else now) - older_than_seconds
    # Every filesystem touch runs in a thread: this sweep runs hourly on the daemon
    # that owns every live session, and on a worker the directory can be an sshfs
    # mount where each stat()/unlink() is a network round-trip.
    candidates, stale_tmp = await asyncio.to_thread(_scan_sweep_candidates, d, cutoff)
    removed = await asyncio.to_thread(_unlink_all, stale_tmp)
    shas = list(candidates)
    referenced: set[str] = set()
    for i in range(0, len(shas), 500):
        chunk = shas[i:i + 500]
        referenced.update((await db.execute(
            select(Attachment.sha256).where(Attachment.sha256.in_(chunk))
        )).scalars().all())
    doomed = [p for sha, files in candidates.items() if sha not in referenced for p in files]
    removed += await asyncio.to_thread(_unlink_all, doomed)
    return removed


def _scan_sweep_candidates(d: Path, cutoff: float) -> tuple[dict[str, list[Path]], list[Path]]:
    """Synchronous half of the sweep (runs in a thread): files older than *cutoff*,
    grouped by sha for the reference check, plus orphaned write_content staging files
    (``.<name>.<pid>.<hex>.tmp`` — nothing references one by name, so stale = gone)."""
    candidates: dict[str, list[Path]] = {}
    stale_tmp: list[Path] = []
    if not d.is_dir():
        return candidates, stale_tmp
    exts = set(_EXT.values())
    for p in d.iterdir():
        try:
            if p.stat().st_mtime > cutoff:
                continue
        except OSError:
            continue
        if p.name.startswith(".") and p.name.endswith(".tmp"):
            stale_tmp.append(p)
            continue
        sha, _, ext = p.name.partition(".")
        if ext not in exts or not is_sha256(sha):
            continue
        candidates.setdefault(sha, []).append(p)
    return candidates, stale_tmp


def _unlink_all(files: list[Path]) -> int:
    """Synchronous unlink (runs in a thread); returns how many were removed."""
    removed = 0
    for p in files:
        try:
            p.unlink()
            removed += 1
        except OSError:
            log.debug("attachment sweep: could not unlink %s", p.name)
    return removed
