"""`device`-scope `ccas2:` tokens for the native Android shell (Android plan 1, Task 3).

A device token rides the existing user-token machinery (`mint_user_token`, the
`AssistantToken` row, `_validate_user_token`) but has its own flag
(`VIBERPIT_DEVICE_TOKENS_ENABLED`) and its own closed route list (`DEVICE_ROUTE_ALLOW`):
it must never pass the assistant allowlist, and an assistant-family token must never
pass the device one. Fixtures are the HTTP and WS external-token tests' own helpers.
"""
from __future__ import annotations

import asyncio
import os
import re
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from server.app import create_app
from server.assistant.policy import (
    ASSISTANT_ROUTE_ALLOW, DEVICE_ROUTE_ALLOW, DISPLAY_ROUTE_ALLOW, OPERATOR_ROUTE_ALLOW,
    device_route_allowed, route_allowed,
)
from server.tests.test_assistant_external_token import _mint_and_insert

_ENV = {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:", "VIBERPIT_DEV": "1",
        "VIBERPIT_TAILNET_ALLOWLIST": "", "VIBERPIT_SESSION_SECRET": "x" * 32,
        "VIBERPIT_ASSISTANT_EXTERNAL_TOKENS": "true",
        "VIBERPIT_DEVICE_TOKENS_ENABLED": "true"}
_BROWSER = {"Tailscale-User-Login": "u@example.com"}
_SID = "12345678-1234-4234-8234-123456789abc"


def _client(env: dict | None = None) -> TestClient:
    with patch.dict(os.environ, env or _ENV):
        app = create_app()
    return TestClient(app)


def _bearer(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


def test_browser_can_mint_device_token():
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            r = c.post("/api/assistant/tokens",
                       json={"scope": "device", "label": "Pixel 9", "ttlDays": 30},
                       headers=_BROWSER)
            assert r.status_code == 201, r.text
            body = r.json()
            assert body["scope"] == "device"
            assert body["label"] == "Pixel 9"
            assert body["token"].startswith("ccas2:")
            # The minted token works on an allowlisted route, as the minting identity.
            me = c.get("/api/auth/me", headers=_bearer(body["token"]))
            assert me.status_code == 200
            assert me.json()["identity"] == "u@example.com"
            # Listed alongside the other ccas2 tokens, never exposing the secret.
            listed = c.get("/api/assistant/tokens", headers=_BROWSER).json()
            assert [t["scope"] for t in listed] == ["device"]
            assert "token" not in listed[0]


def test_bearer_token_cannot_mint_device_token():
    """No token-borne caller can mint. The middleware refuses first (the mint route is on
    neither the assistant nor the device allowlist), so the endpoint's own `via` guard is
    proved separately by calling it with a token-borne request state."""
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            act = _mint_and_insert(c, "u@example.com", "act")
            r = c.post("/api/assistant/tokens", json={"scope": "device", "ttlDays": 7},
                       headers=_bearer(act))
            assert r.status_code == 403
            assert r.json()["error"]["code"] == "ASSISTANT_ROUTE_FORBIDDEN"

            dev = _mint_and_insert(c, "u@example.com", "device")
            r2 = c.post("/api/assistant/tokens", json={"scope": "device", "ttlDays": 7},
                        headers=_bearer(dev))
            assert r2.status_code == 403
            assert r2.json()["error"]["code"] == "DEVICE_ROUTE_FORBIDDEN"

    # Defence in depth: the endpoint itself refuses any token-borne `via`.
    from server.assistant.api import TokenCreateBody, create_token
    for via in ("android-device", "mcp-external", "assistant"):
        req = SimpleNamespace(state=SimpleNamespace(via=via))
        resp = asyncio.run(create_token(TokenCreateBody(scope="device", ttlDays=7),
                                        req, identity="u@example.com", db=None))  # type: ignore[arg-type]
        assert resp.status_code == 403
        assert b"ASSISTANT_RECURSION" in resp.body


def test_device_token_reaches_allowlisted_route():
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            tok = _mint_and_insert(c, "u@example.com", "device")
            r = c.post(f"/api/sessions/{_SID}/prompt", json={"text": "hi"},
                       headers=_bearer(tok))
            assert r.status_code not in (401, 403), r.text
            assert c.get("/api/config", headers=_bearer(tok)).status_code == 200


def test_device_token_refused_outside_allowlist():
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            tok = _mint_and_insert(c, "u@example.com", "device")
            for method, path, body in [
                ("GET", "/api/accounts", None),
                ("POST", "/api/assistant/tokens", {"scope": "act", "ttlDays": 7}),
                ("GET", "/api/assistant/tokens", None),
                # On the assistant allowlist, not the device one: no cross-family pass.
                ("GET", "/api/sessions", None),
                ("POST", f"/api/sessions/{_SID}/interrupt", None),
                ("POST", "/api/deploy/start", {}),
                ("PATCH", f"/api/sessions/{_SID}", {}),
            ]:
                r = c.request(method, path, json=body, headers=_bearer(tok))
                assert r.status_code == 403, (method, path, r.status_code)
                assert r.json()["error"]["code"] == "DEVICE_ROUTE_FORBIDDEN", (method, path)


def test_device_token_works_with_external_tokens_off():
    env = {**_ENV, "VIBERPIT_ASSISTANT_EXTERNAL_TOKENS": "false"}
    with patch.dict(os.environ, env):
        with _client(env) as c:
            tok = _mint_and_insert(c, "u@example.com", "device")
            assert c.get("/api/auth/me", headers=_bearer(tok)).status_code == 200
            # ...while an act token stays off.
            act = _mint_and_insert(c, "u@example.com", "act")
            assert c.get("/api/auth/me", headers=_bearer(act)).status_code == 401


def test_device_token_refused_when_device_tokens_disabled():
    env = {**_ENV, "VIBERPIT_DEVICE_TOKENS_ENABLED": "false"}
    with patch.dict(os.environ, env):
        with _client(env) as c:
            tok = _mint_and_insert(c, "u@example.com", "device")
            r = c.get("/api/auth/me", headers=_bearer(tok))
            assert r.status_code == 401
            mint = c.post("/api/assistant/tokens", json={"scope": "device", "label": "phone", "ttlDays": 7},
                          headers=_BROWSER)
            assert mint.status_code in (403, 422)
            assert mint.json()["error"]["code"] == "DEVICE_TOKENS_DISABLED"
            # The external-token flag is independent: act tokens still work.
            act = _mint_and_insert(c, "u@example.com", "act")
            assert c.get("/api/auth/me", headers=_bearer(act)).status_code == 200


def test_revoked_device_token_is_401():
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            dead = _mint_and_insert(c, "u@example.com", "device", revoked=True)
            assert c.get("/api/auth/me", headers=_bearer(dead)).status_code == 401
            expired = _mint_and_insert(c, "u@example.com", "device", expires_in_s=-10)
            assert c.get("/api/auth/me", headers=_bearer(expired)).status_code == 401
            # And through the real revoke route.
            body = c.post("/api/assistant/tokens",
                          json={"scope": "device", "label": "phone", "ttlDays": 7},
                          headers=_BROWSER).json()
            assert c.get("/api/auth/me", headers=_bearer(body["token"])).status_code == 200
            assert c.delete(f"/api/assistant/tokens/{body['id']}",
                            headers=_BROWSER).status_code == 200
            assert c.get("/api/auth/me", headers=_bearer(body["token"])).status_code == 401


def test_device_token_requests_audit_via_android_device():
    """The route hands `request.state.via` to the action layer, which writes it on the
    audit row; a device token's requests carry `android-device`."""
    seen: dict = {}

    async def _fake_resolve(orch, db, **kw):
        seen.update(kw)
        return {"ok": True}

    with patch.dict(os.environ, _ENV):
        with _client() as c:
            tok = _mint_and_insert(c, "u@example.com", "device")
            with patch("server.api.sessions.session_actions.resolve_permission",
                       _fake_resolve):
                r = c.post(f"/api/sessions/{_SID}/permissions/perm-1",
                           json={"decision": "allow"}, headers=_bearer(tok))
            assert r.status_code == 200, r.text
    assert seen["via"] == "android-device"
    assert seen["identity"] == "u@example.com"


def test_device_token_cannot_create_a_standing_rule():
    """Spec §3: a device token "cannot change … permission rules", so the `/always` route
    has no device row and is refused at the allowlist, before the route ever runs."""
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            tok = _mint_and_insert(c, "u@example.com", "device")
            r = c.post(f"/api/sessions/{_SID}/permissions/perm-1/always",
                       json={"pattern": "Bash(ls:*)", "scope": "session"},
                       headers=_bearer(tok))
            assert r.status_code == 403, r.text
            assert r.json()["error"]["code"] == "DEVICE_ROUTE_FORBIDDEN"
    assert not device_route_allowed("POST", f"/api/sessions/{_SID}/permissions/p1/always")


def test_device_mint_requires_a_label():
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            for body in ({"scope": "device", "ttlDays": 7},
                         {"scope": "device", "ttlDays": 7, "label": ""},
                         {"scope": "device", "ttlDays": 7, "label": "   "}):
                r = c.post("/api/assistant/tokens", json=body, headers=_BROWSER)
                assert r.status_code == 422, (body, r.text)
                assert r.json()["error"]["code"] == "DEVICE_LABEL_REQUIRED"
            # Other scopes keep their optional label.
            ok = c.post("/api/assistant/tokens", json={"scope": "act", "ttlDays": 7},
                        headers=_BROWSER)
            assert ok.status_code == 201
            assert c.get("/api/assistant/tokens", headers=_BROWSER).json()[0]["scope"] == "act"


def test_device_prompt_audit_row_carries_android_device_via():
    """`POST /prompt` writes its `session.prompt` audit row with the request's `via`, so a
    device prompt is not recorded as a browser one."""
    from sqlalchemy import select

    from server.tests.test_send_prompt_route import _FakeSessions, _rec
    rec = _rec()
    rec.id = _SID
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            c.app.state.sessions = _FakeSessions(rec)
            tok = _mint_and_insert(c, "u@example.com", "device")
            r = c.post(f"/api/sessions/{_SID}/prompt", json={"text": "continue"},
                       headers=_bearer(tok))
            assert r.status_code == 200, r.text
            browser = c.post(f"/api/sessions/{_SID}/prompt", json={"text": "again"},
                             headers=_BROWSER)
            assert browser.status_code == 200, browser.text

            async def _rows():
                from server.db import db_session
                from server.db.models import AuditEvent
                async with db_session() as db:
                    return [(e.identity, e.via) for e in (await db.execute(
                        select(AuditEvent).where(AuditEvent.type == "session.prompt")
                        .order_by(AuditEvent.at))).scalars()]

            assert c.portal is not None
            rows = c.portal.call(_rows)
    assert rows == [("u@example.com", "android-device"), ("u@example.com", None)], rows


def test_device_attention_row_is_the_summary_not_the_list():
    """Android plan 4 Task 1A adds exactly one row: the needs-you summary the widget and
    the web badge share. The full session list (titles, repos, text) stays refused."""
    assert ("GET", r"/api/sessions/attention$") in [(m, rx.pattern) for m, rx in DEVICE_ROUTE_ALLOW]
    assert device_route_allowed("GET", "/api/sessions/attention")
    assert device_route_allowed("GET", "/api/sessions/attention?x=1")
    for method, path in [("GET", "/api/sessions"), ("GET", "/api/sessions/"),
                         ("GET", "/api/sessions/attention/x"), ("GET", f"/api/sessions/{_SID}"),
                         ("GET", "/api/sessions/archived"), ("POST", "/api/sessions/attention")]:
        assert not device_route_allowed(method, path), (method, path)


# A device token on a WebSocket (admitted on /ws as a read-only watch, refused on
# /ws/stt) is covered by test_device_watch_ws.py.


def test_display_token_is_not_a_device_token():
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            disp = _mint_and_insert(c, "u@example.com", "display")
            assert c.get("/api/auth/me", headers=_bearer(disp)).status_code == 401


def test_device_and_assistant_allowlists_are_separate():
    """`route_allowed` never consults the device list and `device_route_allowed` never
    consults the assistant/display lists; the device list is API-only (no SPA fallback)."""
    assert DEVICE_ROUTE_ALLOW is not ASSISTANT_ROUTE_ALLOW
    assert not route_allowed("GET", "/api/config")      # device + display row, not assistant
    assert device_route_allowed("GET", "/api/config")
    assert not device_route_allowed("GET", "/api/sessions")
    assert not device_route_allowed("GET", "/")
    assert not device_route_allowed("GET", "/assets/app.js")
    assert not device_route_allowed("POST", "/api/auth/logout")
    assert not device_route_allowed("GET", f"/api/sessions/{_SID}/prompt")
    assert not device_route_allowed("POST", "/api/sessions/batch/prompt")
    assert device_route_allowed("POST", f"/api/sessions/{_SID}/prompt?x=1")
    assert len(DEVICE_ROUTE_ALLOW) == 8
    for table in (DISPLAY_ROUTE_ALLOW, OPERATOR_ROUTE_ALLOW):
        assert table is not DEVICE_ROUTE_ALLOW


_PARAM = re.compile(r"\{[^}]+\}")


def _http_routes(routes, prefix: str = "") -> list[tuple[str, set[str]]]:
    """Every HTTP route as ``(path, methods)``, walking FastAPI ≥0.141's lazy
    ``_IncludedRouter`` wrappers the same way ``test_origin_guard._ws_paths`` does."""
    out: list[tuple[str, set[str]]] = []
    for r in routes:
        inner = getattr(r, "original_router", None)
        if inner is not None:
            ctx = getattr(r, "include_context", None)
            out += _http_routes(inner.routes, prefix + (getattr(ctx, "prefix", "") or ""))
        elif getattr(r, "methods", None):
            out.append((prefix + r.path, set(r.methods)))
    return out


def test_every_device_row_matches_a_real_route():
    with patch.dict(os.environ, _ENV):
        app = create_app()
    routes = _http_routes(app.routes)
    assert len(routes) > 100, "route walk found too few routes to be meaningful"
    for method, rx in DEVICE_ROUTE_ALLOW:
        hits = [p for p, methods in routes
                if method in methods and rx.match(_PARAM.sub(str(uuid.uuid4()), p))]
        assert hits, f"DEVICE_ROUTE_ALLOW row {method} {rx.pattern} matches no route"


def test_device_mint_refused_for_an_unattested_local_process(monkeypatch):
    """A process on the edge host asserting the operator's identity header to loopback is
    not the UI (#2980): it must not mint a 90-day device token. The gate is the shared
    human-only one (`human_gate_via` + `require_human`), as the rules routes use it."""
    from server.auth import identity
    monkeypatch.setattr(identity, "attested_front_end_hop", lambda _conn: False)
    monkeypatch.delenv("VIBERPIT_RULES_TRUST_LOCAL_HOST", raising=False)
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            r = c.post("/api/assistant/tokens",
                       json={"scope": "device", "label": "Pixel 9", "ttlDays": 30},
                       headers=_BROWSER)
            assert r.status_code == 403, r.text
            assert r.json()["error"]["code"] == "DEVICE_MINT_HUMAN_ONLY"
            assert c.get("/api/assistant/tokens", headers=_BROWSER).json() == []


def test_device_mint_admitted_for_local_host_under_the_operator_opt_in(monkeypatch):
    """VIBERPIT_RULES_TRUST_LOCAL_HOST (process env) is the gate's documented escape —
    the emulator dev loop, whose requests reach the host loopback, relies on it."""
    from server.auth import identity
    monkeypatch.setattr(identity, "attested_front_end_hop", lambda _conn: False)
    with patch.dict(os.environ, {**_ENV, "VIBERPIT_RULES_TRUST_LOCAL_HOST": "true"}):
        with _client() as c:
            r = c.post("/api/assistant/tokens",
                       json={"scope": "device", "label": "emulator", "ttlDays": 7},
                       headers=_BROWSER)
            assert r.status_code == 201, r.text


def test_non_device_mint_is_not_behind_the_human_gate(monkeypatch):
    """The human-only gate is for `device` scope; the existing read/act mint is unchanged."""
    from server.auth import identity
    monkeypatch.setattr(identity, "attested_front_end_hop", lambda _conn: False)
    monkeypatch.delenv("VIBERPIT_RULES_TRUST_LOCAL_HOST", raising=False)
    with patch.dict(os.environ, _ENV):
        with _client() as c:
            r = c.post("/api/assistant/tokens", json={"scope": "read", "ttlDays": 7},
                       headers=_BROWSER)
            assert r.status_code == 201, r.text
