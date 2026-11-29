"""Per-account claude.ai connector inventory (account parity, Task 3)."""
from __future__ import annotations

import json
import logging
import time

import httpx
import pytest



from viberpit import paths
from viberpit.creds import write_json_secure
from server.claudeai import connectors as c

SCOPE = "user:mcp_servers"
GMAIL = {
    "id": "mcpsrv_1", "display_name": "Gmail", "url": "https://gmailmcp.googleapis.com/mcp/v1",
    "directory_entry_id": "2701e52f-b826-4aaf-8b25-11f2a97c98b0", "eligible": True,
    "enterprise_managed": False,
}
TOKEN = "sk-ant-oat01-SECRETSECRET"


def _seed(name: str, *, scopes=(SCOPE,), token=TOKEN) -> None:
    write_json_secure(paths.slot_path(name), {
        "accessToken": token, "refreshToken": "r", "scopes": list(scopes),
        "expiresAt": int(time.time() * 1000) + 3_600_000,
    })


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBERPIT_HOME", str(tmp_path / "store"))
    monkeypatch.setattr(c.accounts, "all_accounts", lambda: [("alpha", "anthropic")])
    monkeypatch.setattr(c.accounts, "runner_uses_envelope", lambda n: False)
    c.clear_cache()
    yield
    c.clear_cache()


def _client(handler, calls=None) -> httpx.AsyncClient:
    def wrapped(req: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(req)
        return handler(req)
    return httpx.AsyncClient(transport=httpx.MockTransport(wrapped))


def test_connector_key_prefers_directory_id():
    assert c.connector_key({"directory_entry_id": "abc", "url": "https://x.io/mcp"}) == "dir:abc"


def test_normalize_url_malformed_raises_value_error():
    for bad in ("https://a.com:abc/", "http://[::1/"):
        with pytest.raises(ValueError):
            c.normalize_url(bad)
        assert c.connector_key({"url": bad}) is None


def test_cli_dedupe_signature_keeps_query_drops_slash_and_fragment():
    sig = c.cli_dedupe_signature
    assert sig("HTTPS://H.Example/mcp/?x=1#frag") == "https://h.example/mcp?x=1"
    assert sig("https://h/mcp?x=1") != sig("https://h/mcp?x=2")
    assert sig("https://h/mcp/") == sig("https://h/mcp")
    assert sig("https://h/?x=1") == "https://h/?x=1"
    assert sig("https://h/") == "https://h"
    assert sig("http://[::1/") is None


def test_connector_key_normalizes_url():
    assert c.connector_key({"url": "HTTPS://HuggingFace.co/mcp/"}) == "url:https://huggingface.co/mcp"
    assert c.connector_key({}) is None
    assert c.connector_key({"url": ""}) is None


def test_connector_key_strips_query_userinfo_fragment():
    key = c.connector_key({"url": "https://user:pw@Host.example/mcp/?token=SECRET#x"})
    assert key == "url:https://host.example/mcp"


@pytest.mark.asyncio
async def test_inventory_parses_entries():
    _seed("alpha")
    calls: list = []
    async with _client(lambda r: httpx.Response(200, json={"data": [GMAIL], "next_page": None}), calls) as cl:
        res = await c.fetch_account_connectors("alpha", client=cl)
    assert res.state == "ok" and res.account == "alpha"
    (g,) = res.connectors
    assert g.key == "dir:2701e52f-b826-4aaf-8b25-11f2a97c98b0"
    assert g.display_name == "Gmail" and g.url == GMAIL["url"] and g.eligible is True
    req = calls[0]
    assert req.url.params["limit"] == "1000"
    assert req.url.params["include_additional_installs"] == "true"
    assert req.headers["authorization"] == f"Bearer {TOKEN}"
    assert req.headers["anthropic-beta"] == "mcp-servers-2025-12-04"
    assert "x-organization-uuid" not in req.headers


@pytest.mark.asyncio
async def test_inventory_missing_scope_is_needs_relogin():
    _seed("alpha", scopes=("user:inference",))
    calls: list = []
    async with _client(lambda r: httpx.Response(200, json={"data": []}), calls) as cl:
        res = await c.fetch_account_connectors("alpha", client=cl)
    assert res.state == "needs_relogin" and res.connectors == () and calls == []


@pytest.mark.asyncio
async def test_inventory_401_is_needs_relogin():
    _seed("alpha")
    async with _client(lambda r: httpx.Response(401, json={})) as cl:
        res = await c.fetch_account_connectors("alpha", client=cl)
    assert res.state == "needs_relogin"


@pytest.mark.asyncio
async def test_inventory_500_and_transport_error_are_unknown():
    _seed("alpha")
    async with _client(lambda r: httpx.Response(500)) as cl:
        assert (await c.fetch_account_connectors("alpha", client=cl)).state == "unknown"

    def boom(r):
        raise httpx.ConnectError("nope")
    async with _client(boom) as cl:
        assert (await c.fetch_account_connectors("alpha", client=cl)).state == "unknown"


@pytest.mark.asyncio
async def test_inventory_malformed_response_is_unknown():
    _seed("alpha")
    async with _client(lambda r: httpx.Response(200, json={"oops": 1})) as cl:
        res = await c.fetch_account_connectors("alpha", client=cl)
    assert res.state == "unknown" and res.connectors == ()


@pytest.mark.asyncio
async def test_inventory_follows_pagination():
    _seed("alpha")
    calls: list = []

    def handler(r: httpx.Request) -> httpx.Response:
        if r.url.params.get("page") == "p2":
            return httpx.Response(200, json={"data": [{"id": "b", "url": "https://b.io/mcp"}], "next_page": None})
        return httpx.Response(200, json={"data": [GMAIL], "next_page": "p2"})
    async with _client(handler, calls) as cl:
        res = await c.fetch_account_connectors("alpha", client=cl)
    assert [x.id for x in res.connectors] == ["mcpsrv_1", "b"] and len(calls) == 2


@pytest.mark.asyncio
async def test_inventory_skips_non_anthropic_accounts(monkeypatch):
    monkeypatch.setattr(c.accounts, "all_accounts",
                        lambda: [("alpha", "anthropic"), ("gh", "copilot")])
    _seed("alpha")
    c._transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"data": []}))
    try:
        out = await c.inventory()
    finally:
        c._transport = None
    assert [a.account for a in out] == ["alpha"]


@pytest.mark.asyncio
async def test_inventory_caches_and_refresh_bypasses():
    _seed("alpha")
    n = []

    def handler(r):
        n.append(1)
        return httpx.Response(200, json={"data": []})
    c._transport = httpx.MockTransport(handler)
    try:
        await c.inventory()
        await c.inventory()
        assert len(n) == 1
        await c.inventory(refresh=True)
        assert len(n) == 2
    finally:
        c._transport = None


@pytest.mark.asyncio
async def test_token_never_in_repr_or_logs(caplog):
    _seed("alpha")
    caplog.set_level(logging.DEBUG)
    async with _client(lambda r: httpx.Response(500, text=TOKEN)) as cl:
        res = await c.fetch_account_connectors("alpha", client=cl)
    assert TOKEN not in caplog.text and TOKEN not in repr(res)
    assert TOKEN not in json.dumps([str(x) for x in res.connectors])
