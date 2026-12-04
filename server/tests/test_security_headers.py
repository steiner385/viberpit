"""App-wide HTTP security headers (#1410 FR-G12.13, ASVS 4.0 V14.4).

Every response the edge answers — API JSON, an error, the SPA shell — carries
``X-Content-Type-Options: nosniff``, refuses framing (``frame-ancestors 'none'`` and
the legacy ``X-Frame-Options: DENY``) and a ``Referrer-Policy``. A route that sets its
own (the ``/kiosk`` exchange page's stricter CSP and ``no-referrer``) keeps it.
"""
from __future__ import annotations

import os
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from server.app import create_app

ORIGIN = "https://testserver"
_ENV = {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:", "VIBERPIT_DEV": "1",
        "VIBERPIT_TAILNET_ALLOWLIST": "", "VIBERPIT_SESSION_SECRET": "s" * 32,
        "VIBERPIT_WEBAUTHN_ENABLED": "true", "VIBERPIT_PUBLIC_ORIGIN": ORIGIN}
_TAILNET = {"Tailscale-User-Login": "owner@example.com"}


@pytest.fixture
def client(tmp_path):
    from server.spa import mount_spa
    (tmp_path / "index.html").write_text("<!doctype html><title>shell</title>")
    env = {k: v for k, v in os.environ.items() if k != "VIBERPIT_DEV_INSECURE_COOKIE"}
    env.update(_ENV)
    with patch.dict(os.environ, env, clear=True):
        app = create_app()
        mount_spa(app, tmp_path)
        with TestClient(app, base_url=ORIGIN) as c:
            yield c


def _assert_baseline(resp):
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in resp.headers["content-security-policy"]
    assert resp.headers["referrer-policy"]


@pytest.mark.parametrize("path, headers, status", [
    ("/api/auth/me", _TAILNET, 200),          # authenticated JSON
    ("/api/auth/me", {}, 401),                # the refusal itself
    ("/login", {}, 200),                      # the SPA shell, no identity (passkeys on)
])
def test_every_response_carries_the_baseline(client, path, headers, status):
    resp = client.get(path, headers=headers)
    assert resp.status_code == status
    _assert_baseline(resp)
    assert resp.headers["referrer-policy"] == "same-origin"


def test_a_routes_own_headers_win(client):
    """The /kiosk exchange page sets a stricter CSP and no-referrer; neither is replaced
    and neither is duplicated."""
    resp = client.get("/kiosk")
    assert resp.status_code == 200
    _assert_baseline(resp)
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert resp.headers["content-security-policy"].startswith("default-src 'none'")
    assert len(resp.headers.get_list("content-security-policy")) == 1
    assert len(resp.headers.get_list("referrer-policy")) == 1
