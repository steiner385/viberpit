"""File attachment upload + serve endpoints (single canonical surface).

POST /api/attachments      → streaming upload, hard byte cap, magic-byte sniff,
                             declared-vs-sniffed reconciliation, sha256 dedup,
                             DB row + audit. Returns {id, mediaType, filename,
                             byteSize, url}.
GET  /api/attachments/{id} → serve the bytes for a row by its content-addressed file.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import select

from server.audit import record_audit
from server.auth.middleware import current_identity
from server.db import get_db
from server.db.models import Attachment
from server.sessions.attachments import (
    MAX_BYTES,
    _DECLARED_ONLY,
    AttachmentRefused,
    sniff_media_type,
    storage_path,
    verify_blob,
    write_content,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/attachments", tags=["attachments"])

_CHUNK = 64 * 1024


@router.post("", status_code=status.HTTP_201_CREATED)
async def upload_attachment(
    file: UploadFile = File(...),
    identity: str = Depends(current_identity),
    db=Depends(get_db),
):
    """Accept a multipart file upload; stage it as a DB-backed, deduped attachment.

    - Streams into memory with a hard byte cap (413 if exceeded).
    - Sniffs the real type from magic bytes for binary formats; 400 if unsupported.
    - For text-family types (text/plain, text/csv, application/json) the declared
      Content-Type is trusted (no reliable magic bytes exist for these).
    - Rejects (400) when a sniffed binary type disagrees with the declared type.
    - Dedups by sha256: identical bytes reuse the existing row + on-disk file.
    """
    declared = (file.content_type or "").split(";")[0].strip().lower()

    # Stream into memory with a hard cap; sniff the first chunk for the real type.
    buf = bytearray()
    media_type: str | None = None
    while True:
        chunk = await file.read(_CHUNK)
        if not chunk:
            break
        buf.extend(chunk)
        if media_type is None and len(buf) >= 12:
            media_type = sniff_media_type(bytes(buf[:12]))
        if len(buf) > MAX_BYTES:
            return JSONResponse(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                content={"error": {"code": "too_large",
                                   "message": f"file exceeds {MAX_BYTES} bytes"}},
            )
    if media_type is None:
        media_type = sniff_media_type(bytes(buf[:12]))
    # For text-family types there are no magic bytes — fall back to declared type.
    if media_type is None and declared in _DECLARED_ONLY:
        media_type = declared
    if media_type is None:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"error": {"code": "bad_type",
                               "message": "unsupported file type "
                               "(supported: png/jpeg/webp/gif, pdf, txt/csv/json, zip)"}},
        )
    # Type-confusion defense for binary formats: declared must match the sniff.
    # Skipped for text types since we already resolved via declared.
    if declared and declared != media_type and media_type not in _DECLARED_ONLY:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"error": {"code": "type_mismatch",
                               "message": f"declared {declared!r} but sniffed {media_type!r}"}},
        )

    data = bytes(buf)
    sha = hashlib.sha256(data).hexdigest()

    # Dedup: if an identical-bytes attachment already exists, reuse its row + file.
    existing = (await db.execute(
        select(Attachment).where(Attachment.sha256 == sha)
    )).scalars().first()
    if existing is not None:
        # Ensure the content-addressed file is present (it normally is).
        write_content(data, existing.media_type, sha256=sha)
        await record_audit(db=db, type="attachment.upload", identity=identity,
                           detail={"id": existing.id, "bytes": len(data),
                                   "type": existing.media_type, "dedup": True})
        return JSONResponse(
            status_code=status.HTTP_201_CREATED,
            content={"id": existing.id, "mediaType": existing.media_type,
                     "filename": existing.filename, "byteSize": existing.byte_size,
                     "url": f"/api/attachments/{existing.id}"},
        )

    row = Attachment(
        session_id=None, media_type=media_type,
        filename=(file.filename or "file")[:255],
        byte_size=len(data), sha256=sha, uploaded_by=identity,
    )
    db.add(row)
    await db.flush()  # populate row.id

    write_content(data, media_type, sha256=sha)

    await record_audit(db=db, type="attachment.upload", identity=identity,
                       detail={"id": row.id, "bytes": len(data), "type": media_type})

    return JSONResponse(
        status_code=status.HTTP_201_CREATED,
        content={"id": row.id, "mediaType": media_type, "filename": row.filename,
                 "byteSize": len(data), "url": f"/api/attachments/{row.id}"},
    )


@router.get("/{attachment_id}")
async def serve_attachment(
    attachment_id: str,
    request: Request,
    _identity: str = Depends(current_identity),
    db=Depends(get_db),
):
    """Serve an attachment's bytes by row id → content-addressed file.

    When the file is absent on the edge and the app runs a fleet orchestrator, pull
    the blob once from the worker that holds it (the session's host first), verify
    it against the row's sha256/type, cache it at ``storage_path`` and serve from
    there — so later GETs never cross the wire again. Single-host deployments and
    a fleet-wide miss keep the 404.
    """
    row = (await db.execute(
        select(Attachment).where(Attachment.id == attachment_id)
    )).scalars().first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail={"code": "not_found", "message": "attachment not found"})
    path = storage_path(row.sha256, row.media_type)
    if not path.exists():
        # Read app.state lazily: in remote mode the lifespan swaps in the
        # FleetOrchestrator after routers are built.
        sessions = getattr(request.app.state, "sessions", None)
        pull = getattr(sessions, "pull_attachment_bytes", None)
        if pull is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                                detail={"code": "not_found", "message": "attachment file missing"})
        data = await pull(row.session_id, sha256=row.sha256, media_type=row.media_type)
        if data is None:
            log.info("attachments.pull_failed id=%s reason=not_found", row.id)
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                                detail={"code": "not_found", "message": "attachment file missing"})
        try:
            verify_blob(data, row.media_type, row.sha256)
        except AttachmentRefused as exc:
            # INFO, not WARNING: pull_attachment already verified the blob and logged
            # the one WARNING for a corrupt copy, so this is reachable only with a
            # bypassed transport — a second WARNING site would double-file the issue.
            log.info("attachments.pull_refused id=%s code=%s", row.id, exc.code)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={"code": "attachment_corrupt",
                        "message": f"pulled attachment failed verification ({exc.code})"},
            ) from exc
        await asyncio.to_thread(write_content, data, row.media_type, sha256=row.sha256)
        log.info("attachments.pulled id=%s bytes=%d", row.id, len(data))
    return FileResponse(str(path), media_type=row.media_type,
                        headers={"Cache-Control": "private",
                                 "Content-Disposition": "inline"})
