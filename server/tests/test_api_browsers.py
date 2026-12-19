"""/api/browsers — directory listing and the preferred-browser setting."""
from __future__ import annotations


import pytest
from fastapi.testclient import TestClient

from server.browsers import directory as dir_mod
from server.browsers.probe import Browser, ProbeResult

_H = {"Tailscale-User-Login": "testuser@example.com"}
_ENV = {
    "VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:",
    "VIBERPIT_DEV": "1",
    "VIBERPIT_TAILNET_ALLOWLIST": "",
    "VIBERPIT_ENABLE_CLAUDE_IN_CHROME": "true",
}
_B = Browser("dev1", "Work Mac", "darwin", 1000, "alpha")


class _Probe:
    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, account: str) -> ProbeResult:
        self.calls += 1
        return ProbeResult(account, (_B,) if account == "alpha" else (), None)


@pytest.fixture
def env(monkeypatch):
    from server.config import get_settings
    for k, v in _ENV.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear() if hasattr(get_settings, "cache_clear") else None
    probe = _Probe()

    async def _accts(_n=None):
        return ["alpha"], []

    monkeypatch.setattr(dir_mod, "select_accounts", _accts)
    monkeypatch.setattr(dir_mod, "_directory", dir_mod.BrowserDirectory(probe=probe))
    state = {"accounts": [{"name": "alpha", "enabled": True}]}
    monkeypatch.setattr("viberpit.accounts.list_accounts", lambda: state["accounts"])
    yield probe, state
    if hasattr(get_settings, "cache_clear"):
        get_settings.cache_clear()


def _client() -> TestClient:
    from server.app import create_app
    from server.sessions.orchestrator import SessionOrchestrator
    from server.tests.fakes.fake_factory import fake_sdk_factory

    orch = SessionOrchestrator(sdk_factory=fake_sdk_factory(), poll_interval=9999.0)
    return TestClient(create_app(orchestrator=orch), raise_server_exceptions=False)


def test_requires_identity(env):
    with _client() as c:
        assert c.get("/api/browsers").status_code == 401
        assert c.put("/api/browsers/preferred", json={"deviceId": "dev1"}).status_code == 401
        assert c.delete("/api/browsers/preferred").status_code == 401


def test_get_shape(env):
    with _client() as c:
        body = c.get("/api/browsers", headers=_H).json()
    assert body["enabled"] is True
    assert body["probedAt"]
    assert body["browsers"] == [_B.to_json()]
    assert body["errors"] == {}
    assert body["preferred"] is None


def test_flag_off_short_circuits(env, monkeypatch):
    probe, _ = env
    monkeypatch.setenv("VIBERPIT_ENABLE_CLAUDE_IN_CHROME", "false")
    from server.config import get_settings
    if hasattr(get_settings, "cache_clear"):
        get_settings.cache_clear()
    with _client() as c:
        r = c.get("/api/browsers", headers=_H)
        put = c.put("/api/browsers/preferred", json={"deviceId": "dev1"}, headers=_H)
    assert r.json() == {"enabled": False, "probedAt": None, "browsers": [], "errors": {},
                        "preferred": None}
    assert probe.calls == 0
    assert put.status_code == 409
    assert put.json()["detail"] == "Claude in Chrome is off"


def test_put_stores_and_reports_online(env):
    with _client() as c:
        c.get("/api/browsers", headers=_H)
        r = c.put("/api/browsers/preferred", headers=_H,
                  json={"deviceId": "dev1", "account": "forged", "label": "  Desk  "})
        assert r.status_code == 200
        got = c.get("/api/browsers", headers=_H).json()["preferred"]
    assert got == {"deviceId": "dev1", "account": "alpha", "label": "Desk", "online": True}


def test_put_unknown_device_400(env):
    with _client() as c:
        r = c.put("/api/browsers/preferred", headers=_H, json={"deviceId": "nope"})
    assert r.status_code == 400
    assert r.json()["detail"] == "unknown browser"


def test_disabled_account_is_offline(env):
    _, state = env
    with _client() as c:
        c.put("/api/browsers/preferred", headers=_H, json={"deviceId": "dev1"})
        state["accounts"] = [{"name": "alpha", "enabled": False}]
        got = c.get("/api/browsers", headers=_H).json()["preferred"]
        state["accounts"] = []
        removed = c.get("/api/browsers", headers=_H).json()["preferred"]
    assert got["online"] is False and removed["online"] is False


def test_delete_clears(env):
    with _client() as c:
        c.put("/api/browsers/preferred", headers=_H, json={"deviceId": "dev1"})
        assert c.delete("/api/browsers/preferred", headers=_H).status_code == 200
        assert c.get("/api/browsers", headers=_H).json()["preferred"] is None


# The preferred browser decides which account a session may be moved to without a card
# (use_browser), so only a person may choose it — never an agent token or a local process.

@pytest.mark.parametrize("via", ["assistant", "session", "local", "local-trusted"])
def test_a_non_human_caller_cannot_set_or_clear_the_preferred_browser(env, monkeypatch, via):
    from server.auth import identity
    real = identity.human_gate_via
    forced: dict[str, str | None] = {}
    monkeypatch.setattr(identity, "human_gate_via",
                        lambda req: forced["via"] if forced else real(req))
    with _client() as c:
        assert c.put("/api/browsers/preferred", headers=_H,
                     json={"deviceId": "dev1"}).status_code == 200
        forced["via"] = via
        put = c.put("/api/browsers/preferred", headers=_H, json={"deviceId": "dev1"})
        delete = c.delete("/api/browsers/preferred", headers=_H)
        forced.clear()
        still = c.get("/api/browsers", headers=_H).json()["preferred"]
    assert put.status_code == 403 and delete.status_code == 403
    assert put.json()["detail"]["code"] == delete.json()["detail"]["code"]
    assert still is not None and still["deviceId"] == "dev1"


def test_an_unattested_local_caller_cannot_set_the_preferred_browser(env, monkeypatch):
    from server.auth import identity
    monkeypatch.setattr(identity, "attested_front_end_hop", lambda _conn: False)
    with _client() as c:
        put = c.put("/api/browsers/preferred", headers=_H, json={"deviceId": "dev1"})
        delete = c.delete("/api/browsers/preferred", headers=_H)
    assert put.status_code == 403 and delete.status_code == 403
