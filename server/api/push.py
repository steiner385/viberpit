"""Web Push subscription API: VAPID public key + subscribe/unsubscribe."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from server import config
from server.auth.middleware import current_identity
from server.db import get_db
from server.sessions import push_store

router = APIRouter(prefix="/api/push", tags=["push"])


class SubscriptionKeys(BaseModel):
    p256dh: str
    auth: str


class SubscribeBody(BaseModel):
    endpoint: str
    keys: SubscriptionKeys


@router.get("/config")
async def push_config(identity: str = Depends(current_identity)) -> dict:
    return {"vapidPublicKey": config.VAPID_PUBLIC_KEY, "enabled": bool(config.VAPID_PRIVATE_KEY)}


def _device_token_id(request: Request) -> str | None:
    """The calling device token's id, or None for a browser (or any other) caller."""
    if getattr(request.state, "via", None) != "android-device":
        return None
    return getattr(request.state, "device_token_id", None)


@router.post("/subscribe", response_model=None)
async def subscribe(body: SubscribeBody, request: Request,
                    identity: str = Depends(current_identity),
                    db=Depends(get_db)) -> dict | JSONResponse:
    ok = await push_store.upsert_subscription(
        db, endpoint=body.endpoint, p256dh=body.keys.p256dh, auth=body.keys.auth,
        identity=identity, device_token_id=_device_token_id(request))
    if not ok:
        # The endpoint is another identity's: never re-home it to the caller.
        await db.rollback()
        return JSONResponse(status_code=409, content={"error": {
            "code": "PUSH_ENDPOINT_TAKEN",
            "message": "this push endpoint is registered to another identity"}})
    await db.commit()
    return {"ok": True}


@router.delete("/subscribe")
async def unsubscribe(endpoint: str, request: Request,
                      identity: str = Depends(current_identity), db=Depends(get_db)) -> dict:
    # Confined to the caller's own rows (a device token: its own device's rows). Always
    # {"ok": True}, so the response is no oracle for whether someone else's endpoint exists.
    await push_store.delete_caller_subscription(
        db, endpoint, identity=identity, device_token_id=_device_token_id(request))
    await db.commit()
    return {"ok": True}
