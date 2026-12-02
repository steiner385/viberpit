"""Push subscriptions belong to a device (Android plan 2, Task 2).

A subscription made with a `device`-scope token records that token's id, so revoking
the device deletes its subscriptions and stops its notifications. DELETE /subscribe is
confined to the caller's own identity (a pre-existing hole let any identity delete any
endpoint). The device token may reach the three push routes, and `GET /api/config`
advertises `nativeApp.push` — but never to a display (kiosk) session.
"""
from __future__ import annotations

import hashlib
import os
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from server.app import create_app
from server.assistant.policy import device_route_allowed
from server.assistant.token import mint_user_token

_ENV = {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:", "VIBERPIT_DEV": "1",
        "VIBERPIT_DEV_INSECURE_COOKIE": "1",
        "VIBERPIT_TAILNET_ALLOWLIST": "", "VIBERPIT_SESSION_SECRET": "x" * 32,
        "VIBERPIT_DEVICE_TOKENS_ENABLED": "true"}
_ALICE = {"Tailscale-User-Login": "alice@example.com"}
_BOB = {"Tailscale-User-Login": "bob@example.com"}
_FORM = {"Content-Type": "application/x-www-form-urlencoded"}


@pytest.fixture
def client(monkeypatch):
    import server.config as config
    monkeypatch.setattr(config, "VAPID_PUBLIC_KEY", "PUBKEY")
    monkeypatch.setattr(config, "VAPID_PRIVATE_KEY", "PRIV")
    with patch.dict(os.environ, _ENV):
        app = create_app()
        with TestClient(app) as c:
            yield c


def _device(c: TestClient, identity: str = "alice@example.com") -> tuple[str, dict]:
    """Insert a live device token row; return (token_id, bearer headers)."""
    token_id = str(uuid.uuid4())
    token = mint_user_token(identity, "device", token_id)

    async def _insert() -> None:
        from server.db import db_session
        from server.db.models import AssistantToken
        now = datetime.now(timezone.utc)
        async with db_session() as db:
            db.add(AssistantToken(id=token_id, identity=identity, scope="device",
                                  token_hash=hashlib.sha256(token.encode()).hexdigest(),
                                  expires_at=now + timedelta(hours=1), label="Pixel"))
            await db.commit()

    assert c.portal is not None
    c.portal.call(_insert)
    return token_id, {"Authorization": f"Bearer {token}"}


def _rows(c: TestClient) -> dict[str, tuple[str | None, str | None]]:
    """endpoint -> (identity, device_token_id) for every stored subscription."""
    async def _read():
        from server.db import db_session
        from server.db.models import PushSubscription
        async with db_session() as db:
            rows = (await db.execute(select(PushSubscription))).scalars().all()
            return {r.endpoint: (r.identity, r.device_token_id) for r in rows}

    assert c.portal is not None
    return c.portal.call(_read)


def _sub(endpoint: str) -> dict:
    return {"endpoint": endpoint, "keys": {"p256dh": "k", "auth": "a"}}


def test_device_subscribe_records_token_id(client):
    tid, dev = _device(client)
    r = client.post("/api/push/subscribe", json=_sub("https://push/dev"), headers=dev)
    assert r.status_code == 200, r.text
    assert _rows(client)["https://push/dev"] == ("alice@example.com", tid)


def test_browser_subscribe_has_no_token_id(client):
    r = client.post("/api/push/subscribe", json=_sub("https://push/web"), headers=_ALICE)
    assert r.status_code == 200, r.text
    assert _rows(client)["https://push/web"] == ("alice@example.com", None)


def test_revoking_device_token_deletes_its_subscriptions(client):
    tid1, dev1 = _device(client)
    tid2, dev2 = _device(client)
    client.post("/api/push/subscribe", json=_sub("https://push/a1"), headers=dev1)
    client.post("/api/push/subscribe", json=_sub("https://push/a2"), headers=dev1)
    client.post("/api/push/subscribe", json=_sub("https://push/b"), headers=dev2)
    client.post("/api/push/subscribe", json=_sub("https://push/web"), headers=_ALICE)

    r = client.delete(f"/api/assistant/tokens/{tid1}", headers=_ALICE)
    assert r.status_code == 200, r.text

    rows = _rows(client)
    assert "https://push/a1" not in rows and "https://push/a2" not in rows
    # The other device's row and the browser row survive.
    assert rows["https://push/b"] == ("alice@example.com", tid2)
    assert rows["https://push/web"] == ("alice@example.com", None)
    # The revoked token can no longer subscribe.
    again = client.post("/api/push/subscribe", json=_sub("https://push/a3"), headers=dev1)
    assert again.status_code == 401

    async def _audit():
        from server.db import db_session
        from server.db.models import AuditEvent
        async with db_session() as db:
            return [e.detail for e in (await db.execute(select(AuditEvent))).scalars()
                    if e.type == "assistant.token.revoke"]

    assert client.portal is not None
    assert client.portal.call(_audit) == [{"id": tid1, "subscriptionsDeleted": 2}]


def test_delete_subscription_requires_same_identity(client):
    client.post("/api/push/subscribe", json=_sub("https://push/alice"), headers=_ALICE)
    r = client.delete("/api/push/subscribe", params={"endpoint": "https://push/alice"},
                      headers=_BOB)
    assert r.status_code == 200  # no existence oracle for someone else's endpoint
    assert "https://push/alice" in _rows(client)

    r = client.delete("/api/push/subscribe", params={"endpoint": "https://push/alice"},
                      headers=_ALICE)
    assert r.status_code == 200
    assert "https://push/alice" not in _rows(client)


def test_device_token_cannot_delete_browser_subscription(client):
    """Scope confinement: a device token removes only its own device's rows, even for
    the same identity."""
    _, dev = _device(client)
    client.post("/api/push/subscribe", json=_sub("https://push/web"), headers=_ALICE)
    client.post("/api/push/subscribe", json=_sub("https://push/dev"), headers=dev)
    client.delete("/api/push/subscribe", params={"endpoint": "https://push/web"}, headers=dev)
    assert "https://push/web" in _rows(client)
    client.delete("/api/push/subscribe", params={"endpoint": "https://push/dev"}, headers=dev)
    assert "https://push/dev" not in _rows(client)


def test_device_token_can_reach_push_routes(client):
    assert device_route_allowed("GET", "/api/push/config")
    assert device_route_allowed("POST", "/api/push/subscribe")
    assert device_route_allowed("DELETE", "/api/push/subscribe?endpoint=x")
    assert not device_route_allowed("POST", "/api/push/test")
    _, dev = _device(client)
    r = client.get("/api/push/config", headers=dev)
    assert r.status_code == 200, r.text
    assert r.json() == {"vapidPublicKey": "PUBKEY", "enabled": True}
    assert client.post("/api/push/subscribe", json=_sub("https://push/d"),
                       headers=dev).status_code == 200
    assert client.delete("/api/push/subscribe", params={"endpoint": "https://push/d"},
                         headers=dev).status_code == 200


def test_native_app_push_block(client, monkeypatch):
    import server.config as config
    block = client.get("/api/config", headers=_ALICE).json()["nativeApp"]
    assert block["push"] == {"webpush": True, "actions": True}
    monkeypatch.setattr(config, "VAPID_PRIVATE_KEY", None)
    block = client.get("/api/config", headers=_ALICE).json()["nativeApp"]
    assert block["push"] == {"webpush": False, "actions": True}


def test_native_app_absent_for_display_scope(client):
    r = client.post("/api/assistant/tokens", headers=_ALICE,
                    json={"scope": "display", "ttlDays": 1, "label": "lobby"})
    assert r.status_code == 201, r.text
    ex = client.post("/api/kiosk/session", content=f"token={r.json()['token']}",
                     headers=_FORM, follow_redirects=False)
    assert ex.status_code == 303, ex.text
    body = client.get("/api/config").json()
    assert "nativeApp" not in body


# --- Fix round (controller ruling P2-R3): deliver only to live device tokens. ---


async def _seed_tokens_and_subs(tmp_path):
    from server.db import db_session, init_db
    from server.db.models import AssistantToken
    from server.sessions import push_store

    await init_db(f"sqlite+aiosqlite:///{tmp_path}/t.db")
    now = datetime.now(timezone.utc)
    tokens = {
        "live": dict(expires_at=now + timedelta(hours=1), revoked_at=None),
        "expired": dict(expires_at=now - timedelta(minutes=1), revoked_at=None),
        "revoked": dict(expires_at=now + timedelta(hours=1), revoked_at=now),
    }
    async with db_session() as db:
        for tid, kw in tokens.items():
            db.add(AssistantToken(id=tid, identity="alice@example.com", scope="device",
                                  token_hash="h", label=tid, **kw))
        for name, tid in [("browser", None), ("live", "live"), ("expired", "expired"),
                          ("revoked", "revoked"), ("missing", "no-such-token")]:
            await push_store.upsert_subscription(
                db, endpoint=f"https://push/{name}", p256dh="k", auth="a",
                identity="alice@example.com", device_token_id=tid)
        await db.commit()


@pytest.mark.asyncio
async def test_deliverable_subscriptions_skip_dead_device_tokens(tmp_path):
    from server.db import db_session
    from server.sessions import push_store

    await _seed_tokens_and_subs(tmp_path)
    async with db_session() as db:
        got = {s.endpoint for s in await push_store.list_deliverable_subscriptions(db)}
    assert got == {"https://push/browser", "https://push/live"}


@pytest.mark.asyncio
async def test_webpush_sink_delivers_only_to_live_device_tokens(tmp_path, monkeypatch):
    """Expired token → not delivered; revoked after subscribe (row still present, e.g. a
    subscribe that raced the revoke sweep) → not delivered; browser row → delivered;
    live device token → delivered. notify_cleared rides the same sink."""
    import server.config as config
    from server.sessions import push as push_mod

    await _seed_tokens_and_subs(tmp_path)
    monkeypatch.setattr(config, "VAPID_PRIVATE_KEY", "PRIV")
    sent: list[str] = []

    class _Resp:
        status_code = 201

    def fake_sender(*, subscription_info, data, vapid_private_key, vapid_claims, timeout):
        sent.append(subscription_info["endpoint"])
        return _Resp()

    await push_mod._webpush_sink({"kind": "clear", "tag": "t"}, sender=fake_sender)
    assert sorted(sent) == ["https://push/browser", "https://push/live"]


def test_subscribe_refuses_another_identitys_endpoint(client):
    client.post("/api/push/subscribe", json=_sub("https://push/alice"), headers=_ALICE)
    r = client.post("/api/push/subscribe", json=_sub("https://push/alice"), headers=_BOB)
    assert r.status_code == 409, r.text
    assert _rows(client)["https://push/alice"] == ("alice@example.com", None)


def test_browser_resubscribe_keeps_device_token_id(client):
    tid, dev = _device(client)
    client.post("/api/push/subscribe", json=_sub("https://push/dev"), headers=dev)
    r = client.post("/api/push/subscribe", json=_sub("https://push/dev"), headers=_ALICE)
    assert r.status_code == 200, r.text
    assert _rows(client)["https://push/dev"] == ("alice@example.com", tid)
