"""Persistence for browser Web Push subscriptions."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from server.db.models import PushSubscription
from server.time_iso import iso_utc


async def upsert_subscription(db: AsyncSession, *, endpoint: str, p256dh: str,
                              auth: str, identity: str | None,
                              device_token_id: str | None = None) -> None:
    """Insert or refresh a subscription. ``device_token_id`` is the `device`-scope token
    that made it (NULL for a browser); a re-subscribe restamps it with the caller's."""
    row = await db.get(PushSubscription, endpoint)
    if row is None:
        db.add(PushSubscription(endpoint=endpoint, p256dh=p256dh, auth=auth,
                                identity=identity, device_token_id=device_token_id,
                                created_at=iso_utc(datetime.now(timezone.utc).replace(tzinfo=None))))
    else:
        row.p256dh, row.auth, row.identity = p256dh, auth, identity
        row.device_token_id = device_token_id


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
    return list((await db.execute(select(PushSubscription))).scalars().all())
