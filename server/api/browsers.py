"""Claude in Chrome browser directory + the preferred-browser setting."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from server.audit import record_audit
from server.auth import identity as auth_identity
from server.auth.middleware import current_identity
from server.config import get_settings
from server.db import get_db, get_or_create_app_settings
from server.sessions.session_actions import (SESSION_CONTROL_HUMAN_ONLY_CODE, ActionError,
                                             require_human)

router = APIRouter(prefix="/api/browsers", tags=["browsers"])

_MAX_LABEL = 60


class PreferredBody(BaseModel):
    deviceId: str  # the account always comes from the directory snapshot, never the body
    label: str | None = None


def _require_person(identity: str, request: Request) -> None:
    """The preferred browser is the account ``use_browser`` may move a session to without
    a card, so only a person picks it — never an agent token or a process on this host,
    even with the operator's local-host trust on (it would self-approve a silent
    cross-account switch)."""
    try:
        require_human(identity, auth_identity.human_gate_via(request),
                      action="choose the browser sessions use",
                      code=SESSION_CONTROL_HUMAN_ONLY_CODE, trust_local_host=False)
    except ActionError as exc:
        raise HTTPException(status_code=exc.http,
                            detail={"code": exc.code, "message": exc.message}) from exc


@router.get("")
async def get_browsers(request: Request, refresh: int = 0,
                       _identity: str = Depends(current_identity)) -> dict:
    return await request.app.state.sessions.list_browsers(refresh=bool(refresh))


@router.put("/preferred")
async def put_preferred(request: Request, body: PreferredBody,
                        identity: str = Depends(current_identity), db=Depends(get_db)) -> dict:
    _require_person(identity, request)
    if not get_settings().claude_in_chrome_enabled:
        raise HTTPException(status_code=409, detail="Claude in Chrome is off")
    listing = await request.app.state.sessions.list_browsers(refresh=False)
    match = next((b for b in listing["browsers"] if b["deviceId"] == body.deviceId), None)
    if match is None:
        raise HTTPException(status_code=400, detail="unknown browser")
    label = (body.label or "").strip()[:_MAX_LABEL] or None
    row = await get_or_create_app_settings(db)
    row.preferred_browser_device_id = match["deviceId"]
    row.preferred_browser_account = match["account"]
    row.preferred_browser_label = label
    await record_audit(db, "browser.preferred.set", identity,
                       {"deviceId": match["deviceId"], "account": match["account"]})
    await db.commit()
    return await request.app.state.sessions.list_browsers(refresh=False)


@router.delete("/preferred")
async def delete_preferred(request: Request, identity: str = Depends(current_identity),
                           db=Depends(get_db)) -> dict:
    _require_person(identity, request)
    row = await get_or_create_app_settings(db)
    row.preferred_browser_device_id = None
    row.preferred_browser_account = None
    row.preferred_browser_label = None
    await record_audit(db, "browser.preferred.clear", identity, {})
    await db.commit()
    return await request.app.state.sessions.list_browsers(refresh=False)
