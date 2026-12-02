"""Persistence for browser Web Push subscriptions."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from server.db.clock import db_utc_now
from server.db.models import AssistantToken, PushSubscription
from server.time_iso import iso_utc


async def upsert_subscription(db: AsyncSession, *, endpoint: str, p256dh: str,
                              auth: str, identity: str | None,
                              device_token_id: str | None = None) -> bool:
    """Insert or refresh a subscription; return False (and change nothing) when the
    endpoint already belongs to a different identity. ``device_token_id`` is the
    `device`-scope token that made it (NULL for a browser); a re-subscribe by a device
    restamps it, but a browser re-subscribe (NULL) never clears a device's id — that
    would release the row from its device's revocation."""
    row = await db.get(PushSubscription, endpoint)
    if row is None:
        db.add(PushSubscription(endpoint=endpoint, p256dh=p256dh, auth=auth,
                                identity=identity, device_token_id=device_token_id,
                                created_at=iso_utc(datetime.now(timezone.utc).replace(tzinfo=None))))
        return True
    if row.identity is not None and row.identity != identity:
        return False
    row.p256dh, row.auth, row.identity = p256dh, auth, identity
    if device_token_id is not None:
        row.device_token_id = device_token_id
    return True


async def delete_subscription(db: AsyncSession, endpoint: str) -> None:
    """Unconditional delete by endpoint — for the server's own pruning of an endpoint the
    push service reported gone. A caller-initiated unsubscribe uses
    ``delete_caller_subscription``, which is confined to the caller."""
    await db.execute(delete(PushSubscription).where(PushSubscription.endpoint == endpoint))


async def delete_caller_subscription(db: AsyncSession, endpoint: str, *, identity: str,
                                     device_token_id: str | None) -> int:
    """Delete ``endpoint`` only if it belongs to ``identity``; a device token (non-None
    ``device_token_id``) is further confined to its own device's rows. Returns rows deleted."""
    stmt = delete(PushSubscription).where(PushSubscription.endpoint == endpoint,
                                          PushSubscription.identity == identity)
    if device_token_id is not None:
        stmt = stmt.where(PushSubscription.device_token_id == device_token_id)
    result = await db.execute(stmt)
    return int(getattr(result, "rowcount", 0) or 0)


async def delete_device_subscriptions(db: AsyncSession, device_token_id: str) -> int:
    """Delete every subscription made by device token ``device_token_id`` (its revocation).
    Returns rows deleted."""
    result = await db.execute(delete(PushSubscription).where(
        PushSubscription.device_token_id == device_token_id))
    return int(getattr(result, "rowcount", 0) or 0)


async def list_subscriptions(db: AsyncSession) -> list[PushSubscription]:
    """Every stored row, deliverable or not. Delivery uses
    ``list_deliverable_subscriptions``."""
    return list((await db.execute(select(PushSubscription))).scalars().all())


async def list_deliverable_subscriptions(db: AsyncSession) -> list[PushSubscription]:
    """The rows a push may go to: browser rows (NULL ``device_token_id``) and rows whose
    device token exists, is unrevoked and unexpired. A revoked, expired or missing token
    is dropped here even if its row survived the revoke sweep (a subscribe that raced the
    revocation) or was never revoked at all (expiry)."""
    now = (await db.execute(select(db_utc_now()))).scalar_one()
    if now.tzinfo is not None:
        now = now.astimezone(timezone.utc).replace(tzinfo=None)
    rows = (await db.execute(
        select(PushSubscription, AssistantToken)
        .outerjoin(AssistantToken, AssistantToken.id == PushSubscription.device_token_id)
    )).all()
    out: list[PushSubscription] = []
    for sub, tok in rows:
        if sub.device_token_id is None:
            out.append(sub)
            continue
        if tok is None or tok.revoked_at is not None:
            continue
        # Normalised to naive UTC exactly as the middleware's token check does: the
        # column is tz-aware, so Postgres hands back an aware value and SQLite a naive one.
        expires_at = tok.expires_at
        if expires_at.tzinfo is not None:
            expires_at = expires_at.astimezone(timezone.utc).replace(tzinfo=None)
        if expires_at > now:
            out.append(sub)
    return out
