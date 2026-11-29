"""Lift a claude.ai connector into shared MCP (account parity, Task 5)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from server.app import create_app
from server.api import library
from server.claudeai import lifted
from server.claudeai.connectors import AccountConnectors, Connector
from server.claudeai.lifted import lift_server_name
from server.db import db_session
from server.db.models import AuditEvent

IDENTITY_HEADERS = {"Tailscale-User-Login": "libtest@example.com"}
URL = "https://mcp.example.com/gmail?token=SECRET"


def _conn(key="dir:gmail", name="Gmail Tools", url=URL) -> Connector:
    return Connector(key=key, id="x", display_name=name, url=url, directory_entry_id=None,
                     eligible=True)


def _inv(account, *conns, state="ok") -> AccountConnectors:
    return AccountConnectors(account=account, state=state, connectors=tuple(conns))


def _audits(c, type_: str) -> list[dict]:
    async def _read():
        async with db_session() as db:
            return [dict(r.detail or {}) for r in (await db.execute(
                select(AuditEvent).where(AuditEvent.type == type_).order_by(
                    AuditEvent.at))).scalars().all()]

    return c.portal.call(_read)


def test_lift_server_name_slug_and_suffix():
    assert lift_server_name("Gmail Tools", set()) == "gmail-tools"
    assert lift_server_name("Gmail Tools", {"gmail-tools"}) == "gmail-tools-2"
    assert lift_server_name("Gmail Tools", {"gmail-tools", "gmail-tools-2"}) == "gmail-tools-3"
    assert lift_server_name("***", set()) == "connector"


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base = tmp_path / "shared"
    base.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(base))
    monkeypatch.setenv("VIBERPIT_HOME", str(tmp_path / "home"))
    (tmp_path / "home" / "store").mkdir(parents=True)
    (base / "settings.json").write_text(json.dumps({}))
    return tmp_path


@pytest.fixture()
def client(home, monkeypatch: pytest.MonkeyPatch, isolated_db):
    async def fake_inventory(*, refresh=False):
        return [_inv("b", _conn(url=None)), _inv("a", _conn())]

    monkeypatch.setattr(library.connectors, "inventory", fake_inventory)
    with TestClient(create_app()) as c:
        yield c


def _lift(client, key="dir:gmail", body=None):
    return client.post(f"/api/library/parity/connectors/{key}/lift",
                       json={"confirm": True} if body is None else body, headers=IDENTITY_HEADERS)


def _servers(home) -> dict:
    p = home / "home" / "store" / "claude.shared.json"
    return json.loads(p.read_text()).get("mcpServers", {}) if p.exists() else {}


def test_lift_requires_confirm(client, home):
    for body in ({}, {"confirm": False}):
        r = _lift(client, body=body)
        assert r.status_code == 400 and r.json()["detail"]["error"] == "confirm_required"
    assert _servers(home) == {}


def test_lift_unknown_key_404(client):
    assert _lift(client, key="dir:nope").status_code == 404


def test_lift_without_url_409(client, monkeypatch):
    async def inv(*, refresh=False):
        return [_inv("a", _conn(url=None))]

    monkeypatch.setattr(library.connectors, "inventory", inv)
    r = _lift(client)
    assert r.status_code == 409 and r.json()["detail"]["error"] == "no_url"


def test_lift_refused_on_worker(client, home, monkeypatch):
    monkeypatch.setattr(library.fleet_role, "is_worker", lambda: True)
    r = _lift(client)
    assert r.status_code == 403 and r.json()["detail"]["error"] == "worker_read_only"
    assert _servers(home) == {}


def test_lift_writes_shared_server_and_audits(client, home):
    r = _lift(client)
    assert r.status_code == 200
    assert r.json() == {"server_name": "gmail-tools", "created": True}
    assert _servers(home)["gmail-tools"] == {"type": "http", "url": URL}
    assert lifted.load()["dir:gmail"].server_name == "gmail-tools"

    assert _audits(client, "claudeai_connector_lifted") == [
        {"key": "dir:gmail", "server_name": "gmail-tools"}]
    assert "SECRET" not in client.get("/api/library/parity", headers=IDENTITY_HEADERS).text


def test_lift_name_collision_suffix(client, home):
    client.put("/api/library/mcp/gmail-tools", json={"config": {"type": "http", "url": "https://other/mcp"}},
               headers=IDENTITY_HEADERS)
    r = _lift(client)
    assert r.json() == {"server_name": "gmail-tools-2", "created": True}
    assert set(_servers(home)) == {"gmail-tools", "gmail-tools-2"}


def test_lift_reuses_existing_server_with_same_url(client, home):
    client.put("/api/library/mcp/mine", json={"config": {"type": "http", "url": "HTTPS://MCP.example.com/gmail?token=SECRET"}},
               headers=IDENTITY_HEADERS)
    r = _lift(client)
    assert r.json() == {"server_name": "mine", "created": False}
    assert set(_servers(home)) == {"mine"}
    assert lifted.load()["dir:gmail"].server_name == "mine"


def test_lift_url_keyed_connector_never_audits_query(client, home, monkeypatch):
    async def inv(*, refresh=False):
        return [_inv("a", _conn(key="url:https://mcp.example.com/gmail", url=URL))]

    monkeypatch.setattr(library.connectors, "inventory", inv)
    r = _lift(client, key="url:https://mcp.example.com/gmail")
    assert r.status_code == 200 and r.json()["created"] is True
    assert _servers(home)["gmail-tools"] == {"type": "http", "url": URL}
    audits = _audits(client, "claudeai_connector_lifted")
    assert audits and "SECRET" not in json.dumps(audits)


def test_lift_config_unreadable_409(client, home):
    (home / "home" / "store" / "claude.shared.json").write_text("not json")
    r = _lift(client)
    assert r.status_code == 409 and r.json()["error"] == "config_unreadable"


def _put_user_server(client, name, url):
    r = client.put(f"/api/library/mcp/{name}", json={"config": {"type": "http", "url": url}},
                   headers=IDENTITY_HEADERS)
    assert r.status_code == 200


def test_lift_does_not_reuse_server_differing_only_by_query(client, home, monkeypatch):
    async def inv(*, refresh=False):
        return [_inv("a", _conn(url="https://h.example/mcp?x=2"))]

    monkeypatch.setattr(library.connectors, "inventory", inv)
    _put_user_server(client, "mine", "https://h.example/mcp?x=1")
    r = _lift(client)
    assert r.json() == {"server_name": "gmail-tools", "created": True}
    assert set(_servers(home)) == {"mine", "gmail-tools"}


def test_lift_reuses_server_with_identical_url_including_query(client, home, monkeypatch):
    async def inv(*, refresh=False):
        return [_inv("a", _conn(url="https://h.example/mcp?x=1"))]

    monkeypatch.setattr(library.connectors, "inventory", inv)
    _put_user_server(client, "mine", "HTTPS://H.example/mcp/?x=1")
    assert _lift(client).json() == {"server_name": "mine", "created": False}


def test_lift_skips_shared_server_with_malformed_url(client, home):
    _put_user_server(client, "broken", "https://a.com:abc/")
    r = _lift(client)
    assert r.status_code == 200 and r.json() == {"server_name": "gmail-tools", "created": True}


@pytest.mark.parametrize("key", ["dir:gmail", "url:https://a.com/x"])
def test_lift_connector_with_malformed_url_is_409_no_url(client, monkeypatch, key):
    async def inv(*, refresh=False):
        return [_inv("a", _conn(key=key, url="https://a.com:abc/"))]

    monkeypatch.setattr(library.connectors, "inventory", inv)
    r = _lift(client, key=key)
    assert r.status_code == 409 and r.json()["detail"]["error"] == "no_url"


def test_lift_validates_config_like_put_mcp(client, home, monkeypatch):
    monkeypatch.setattr(library.mutate, "validate_mcp_config", lambda cfg: "bad config")
    r = _lift(client)
    assert r.status_code == 400
    assert r.json()["detail"] == {"error": "invalid_config", "message": "bad config"}
    assert _servers(home) == {}
