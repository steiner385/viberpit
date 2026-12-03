"""GET /api/config advertises the `nativeApp` capability block (Android shell)."""
from __future__ import annotations

import os
from unittest.mock import patch

from fastapi.testclient import TestClient

H = {"Tailscale-User-Login": "testuser@example.com"}


def _client():
    from server.app import create_app
    from server.sessions.orchestrator import SessionOrchestrator
    from server.tests.fakes.fake_factory import fake_sdk_factory

    with patch.dict(os.environ, {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:",
                                 "VIBERPIT_DEV": "1", "VIBERPIT_TAILNET_ALLOWLIST": ""}):
        orch = SessionOrchestrator(sdk_factory=fake_sdk_factory())
        return TestClient(create_app(orchestrator=orch), raise_server_exceptions=False)


def _native_app(env: dict[str, str], unset: tuple[str, ...] = ()) -> dict:
    client = _client()
    with patch.dict(os.environ, env):
        for name in unset:
            os.environ.pop(name, None)
        return client.get("/api/config", headers=H).json()["nativeApp"]


def test_config_advertises_native_app_level():
    block = _native_app({}, unset=("VIBERPIT_DEVICE_TOKENS_ENABLED",
                                   "VIBERPIT_ASSISTANT_TOKEN_MAX_DAYS"))
    import server.config as config
    assert block == {"apiLevel": 1, "deviceTokens": True, "deviceTokenMaxDays": 90,
                     "push": {"webpush": bool(config.VAPID_PRIVATE_KEY), "actions": True},
                     "voiceWatch": True, "share": True, "attention": True}


def test_config_device_tokens_flag_off():
    assert _native_app({"VIBERPIT_DEVICE_TOKENS_ENABLED": "false"})["deviceTokens"] is False


def test_config_device_token_max_days_follows_assistant_setting():
    assert _native_app({"VIBERPIT_ASSISTANT_TOKEN_MAX_DAYS": "30"})["deviceTokenMaxDays"] == 30


def test_config_advertises_share():
    """The SPA this server serves can take a shared payload over the bridge (Plan 4)."""
    assert _native_app({})["share"] is True


def test_config_advertises_attention():
    """This server serves `GET /api/sessions/attention` (Plan 4 Task 1A); the widget
    reads an absent flag as an older server and shows "Update server"."""
    assert _native_app({})["attention"] is True


def test_native_app_block_absent_for_display_scope():
    """Neither flag, nor the rest of the block, reaches a display (kiosk) session."""
    env = {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:", "VIBERPIT_DEV": "1",
           "VIBERPIT_DEV_INSECURE_COOKIE": "1", "VIBERPIT_TAILNET_ALLOWLIST": "",
           "VIBERPIT_SESSION_SECRET": "x" * 32}
    from server.app import create_app
    with patch.dict(os.environ, env):
        with TestClient(create_app()) as c:
            minted = c.post("/api/assistant/tokens", headers=H,
                            json={"scope": "display", "ttlDays": 1, "label": "lobby"})
            assert minted.status_code == 201, minted.text
            ex = c.post("/api/kiosk/session", content=f"token={minted.json()['token']}",
                        headers={"Content-Type": "application/x-www-form-urlencoded"},
                        follow_redirects=False)
            assert ex.status_code == 303, ex.text
            body = c.get("/api/config").json()
    assert "nativeApp" not in body
    assert "share" not in body and "attention" not in body
