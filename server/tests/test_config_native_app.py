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
                     "voiceWatch": True}


def test_config_device_tokens_flag_off():
    assert _native_app({"VIBERPIT_DEVICE_TOKENS_ENABLED": "false"})["deviceTokens"] is False


def test_config_device_token_max_days_follows_assistant_setting():
    assert _native_app({"VIBERPIT_ASSISTANT_TOKEN_MAX_DAYS": "30"})["deviceTokenMaxDays"] == 30
