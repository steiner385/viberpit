"""A session pinned to a named fleet host runs there or is refused.

The assistant's ``create_session`` tool (and any REST caller with ``hostStrict``)
reuses the UI's ``host`` field, made strict: the router returns that host alone or
refuses with why and which hosts could take it, and the fleet never fails over or
queues it. A queued pin would not stay pinned — the capacity queue has no host
affinity, and any host with a free slot adopts an entry — so a full pinned host is
a refusal. Without ``host`` placement is the automatic ranking it always was.
"""
from __future__ import annotations

import json
import os
import tempfile
import types
from typing import cast
from unittest.mock import patch

import httpx
import pytest

from server.sessions.fleet_orchestrator import FleetOrchestrator
from server.sessions.fleet_router import (
    FleetRouter,
    NoHostAvailable,
    PinnedHostUnavailable,
    UnknownHost,
)


# --- FleetRouter.pick(strict=True) against a real registry --------------------

async def _router(tmp_path, *hosts) -> FleetRouter:
    from server.db import db_session, init_db
    await init_db(db_url=f"sqlite+aiosqlite:///{tmp_path / 'pin.db'}")
    async with db_session() as db:
        for h in hosts:
            db.add(h)
    r = FleetRouter()
    for h in hosts:
        r.add(h.name, object())
    return r


def _host(name: str, **kw):
    from server.db.models import Host
    kw.setdefault("healthy", True)
    return Host(name=name, endpoint=f"unix:///{name}", **kw)


@pytest.mark.asyncio
async def test_default_pick_still_fails_over(tmp_path):
    r = await _router(tmp_path, _host("dobby", load_avg=9.0), _host("thready", load_avg=0.1))
    assert await r.pick() == ["thready", "dobby"]
    assert await r.pick(prefer="dobby") == ["dobby", "thready"]


@pytest.mark.asyncio
async def test_strict_pick_returns_only_the_pinned_host(tmp_path):
    r = await _router(tmp_path, _host("dobby", load_avg=9.0), _host("thready", load_avg=0.1))
    assert await r.pick(prefer="dobby", strict=True) == ["dobby"]


@pytest.mark.asyncio
async def test_strict_pick_unknown_host_lists_the_valid_hosts(tmp_path):
    r = await _router(tmp_path, _host("dobby"), _host("thready"), _host("rocky", enabled=False))
    with pytest.raises(UnknownHost) as ei:
        await r.pick(prefer="dobbby", strict=True)
    msg = str(ei.value)
    assert "'dobbby'" in msg
    assert "can take it now: dobby, thready" in msg


@pytest.mark.parametrize("pinned, reason", [
    (dict(enabled=False), "is disabled"),
    (dict(healthy=False), "is unhealthy"),
    (dict(healthy=None), "has not passed a health probe yet"),
    (dict(active_sessions=4, max_sessions=4), "is at its session cap (4/4)"),
])
@pytest.mark.asyncio
async def test_strict_pick_refuses_an_undispatchable_host_naming_why(tmp_path, pinned, reason):
    r = await _router(tmp_path, _host("dobby", **pinned), _host("thready"))
    with pytest.raises(PinnedHostUnavailable) as ei:
        await r.pick(prefer="dobby", strict=True)
    exc = ei.value
    assert isinstance(exc, NoHostAvailable), "every existing NoHostAvailable catch still applies"
    assert (exc.host, exc.reason, exc.valid_hosts) == ("dobby", reason, ["thready"])
    assert "Hosts that can take it now: thready" in str(exc)


@pytest.mark.asyncio
async def test_strict_pick_with_nothing_else_available_says_none(tmp_path):
    r = await _router(tmp_path, _host("dobby", healthy=False))
    with pytest.raises(PinnedHostUnavailable, match="can take it now: none"):
        await r.pick(prefer="dobby", strict=True)


# --- FleetOrchestrator.create_session(strict_host=True) -----------------------

class _Orch:
    def __init__(self, name: str, create_exc: Exception | None = None) -> None:
        self.name, self.create_exc = name, create_exc
        self.creates: list[dict] = []

    async def create_session(self, **kwargs):
        self.creates.append(dict(kwargs))
        if self.create_exc is not None:
            raise self.create_exc
        return types.SimpleNamespace(id=f"s-{self.name}", host=None,
                                     status="queued" if kwargs.get("queue_only") else "idle")


class _Router:
    """Scripted ``pick``: a strict pin of a host outside ``with_room`` is refused, the
    way the real router does it; ``healthy`` is the capacity-exempt answer."""

    def __init__(self, orchs, *, with_room, healthy):
        self._orchs, self.with_room, self.healthy = orchs, with_room, healthy
        self.picks: list[dict] = []

    def get(self, name):
        return self._orchs[name]

    def names(self):
        return sorted(self._orchs)

    async def pick(self, *, prefer=None, engine=None, platform=None,
                   expected_contract_sha256=None, ignore_capacity=False, **kw):
        self.picks.append(dict(prefer=prefer, ignore_capacity=ignore_capacity, **kw))
        order = self.healthy if ignore_capacity else self.with_room
        if kw.get("strict"):
            if prefer in order:
                return [prefer]
            raise PinnedHostUnavailable(prefer, "is at its session cap (4/4)", order)
        if not order:
            raise NoHostAvailable("no enabled, healthy host with capacity")
        if prefer in order:
            order = [prefer] + [h for h in order if h != prefer]
        return list(order)


def _fleet(router: _Router) -> FleetOrchestrator:
    fo = FleetOrchestrator(cast(FleetRouter, router), primary="thready")

    async def _stamp(session_id: str, host: str) -> None:
        return None

    fo._stamp_host = _stamp  # type: ignore[method-assign]
    return fo


@pytest.mark.asyncio
async def test_unpinned_create_keeps_automatic_placement():
    thready, dobby = _Orch("thready"), _Orch("dobby")
    router = _Router({"thready": thready, "dobby": dobby},
                     with_room=["thready", "dobby"], healthy=["thready", "dobby"])
    rec = await _fleet(router).create_session(name="x")
    assert rec.host == "thready"
    assert "strict" not in router.picks[0], "an unpinned pick is byte-identical"


@pytest.mark.asyncio
async def test_pinned_create_runs_on_the_named_host():
    thready, dobby = _Orch("thready"), _Orch("dobby")
    router = _Router({"thready": thready, "dobby": dobby},
                     with_room=["thready", "dobby"], healthy=["thready", "dobby"])
    rec = await _fleet(router).create_session(name="x", prefer="dobby", strict_host=True)
    assert rec.host == "dobby"
    assert router.picks[0]["strict"] is True
    assert thready.creates == []
    assert "strict_host" not in dobby.creates[0], "the pin never reaches a daemon"


@pytest.mark.asyncio
async def test_pinned_create_does_not_cascade_when_the_spawn_fails():
    thready, dobby = _Orch("thready"), _Orch("dobby", create_exc=RuntimeError("spawn failed"))
    router = _Router({"thready": thready, "dobby": dobby},
                     with_room=["thready", "dobby"], healthy=["thready", "dobby"])
    with pytest.raises(RuntimeError, match="spawn failed"):
        await _fleet(router).create_session(name="x", prefer="dobby", strict_host=True)
    assert thready.creates == []


@pytest.mark.asyncio
async def test_pinned_create_on_a_full_host_is_refused_not_queued():
    """An unpinned create on a full fleet queues (test_fleet_queue_on_host_capacity);
    a pinned one is refused, since a queue entry may be started on any host."""
    thready, dobby = _Orch("thready"), _Orch("dobby")
    router = _Router({"thready": thready, "dobby": dobby},
                     with_room=["thready"], healthy=["thready", "dobby"])
    with pytest.raises(PinnedHostUnavailable) as ei:
        await _fleet(router).create_session(name="x", prefer="dobby", strict_host=True)
    assert ei.value.valid_hosts == ["thready"]
    assert thready.creates == [] and dobby.creates == []
    assert [p["ignore_capacity"] for p in router.picks] == [False], "no queue placement asked"


# --- POST /api/sessions: hostStrict → strict_host, typed refusal ---------------

_H = {"Tailscale-User-Login": "testuser@example.com"}


def _client(orch, db_url):
    from fastapi.testclient import TestClient
    from server.app import create_app
    from server.sessions.orchestrator import SessionOrchestrator
    from server.tests.test_sessions_create_host_prefer import _make_env
    from server.tests.fakes.fake_factory import fake_sdk_factory
    with patch.dict(os.environ, _make_env(db_url)):
        app = create_app(orchestrator=SessionOrchestrator(
            sdk_factory=fake_sdk_factory(), poll_interval=9999.0, usage_fn=lambda n: None))
    app.state.sessions = orch
    return TestClient(app, raise_server_exceptions=False)


def _post(orch, body):
    from server.tests.test_sessions_create_host_prefer import _make_env
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
        db_url = f"sqlite+aiosqlite:///{tf.name}"
    try:
        client = _client(orch, db_url)
        with patch.dict(os.environ, _make_env(db_url)), client:
            return client.post("/api/sessions", json=body, headers=_H)
    finally:
        os.unlink(tf.name)


def test_rest_host_strict_forwards_the_pin():
    from server.tests.test_sessions_create_host_prefer import FakeOrch
    fake = FakeOrch()
    resp = _post(fake, {"initialPrompt": "hi", "host": "dobby", "hostStrict": True})
    assert resp.status_code == 201, resp.text
    assert fake.last_create_kwargs["prefer"] == "dobby"
    assert fake.last_create_kwargs["strict_host"] is True


def test_rest_without_host_strict_sends_no_pin():
    from server.tests.test_sessions_create_host_prefer import FakeOrch
    fake = FakeOrch()
    resp = _post(fake, {"initialPrompt": "hi", "host": "dobby"})
    assert resp.status_code == 201, resp.text
    assert "strict_host" not in fake.last_create_kwargs


def test_rest_host_strict_without_host_is_a_400():
    from server.tests.test_sessions_create_host_prefer import FakeOrch
    fake = FakeOrch()
    resp = _post(fake, {"initialPrompt": "hi", "hostStrict": True})
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"]["code"] == "host_required"
    assert fake.last_create_kwargs == {}


def test_rest_pinned_host_unavailable_is_a_typed_409():
    from server.tests.test_sessions_create_host_prefer import FakeOrch

    class _Full(FakeOrch):
        async def create_session(self, **kwargs):
            raise PinnedHostUnavailable("dobby", "is at its session cap (4/4)", ["thready"])

    resp = _post(_Full(), {"initialPrompt": "hi", "host": "dobby", "hostStrict": True})
    assert resp.status_code == 409, resp.text
    err = resp.json()["error"]
    assert err["code"] == "pinned_host_unavailable"
    assert (err["host"], err["reason"], err["validHosts"]) == (
        "dobby", "is at its session cap (4/4)", ["thready"])


# --- the assistant's create_session tool --------------------------------------

def _tool_call(args, response):
    from server.assistant.client import AssistantApi
    from server.assistant.tools import build_tools
    seen: list[dict] = []

    def handler(req):
        seen.append(json.loads(req.content))
        return response

    api = AssistantApi(base_url="http://edge", token="t", session_id="sess-a",
                       transport=httpx.MockTransport(handler))
    tool = next(t for t in build_tools(api) if t.name == "create_session")
    return seen, tool


@pytest.mark.asyncio
async def test_tool_without_host_leaves_placement_automatic():
    seen, tool = _tool_call(None, httpx.Response(201, json={"id": "s1", "status": "idle"}))
    out = await tool.handler({"prompt": "go"})
    assert "host" not in seen[0] and "hostStrict" not in seen[0]
    assert "host" not in json.loads(out["content"][0]["text"])["data"]


@pytest.mark.asyncio
async def test_tool_with_host_pins_it_and_reports_where_it_landed():
    seen, tool = _tool_call(None, httpx.Response(
        201, json={"id": "s1", "status": "idle", "host": "dobby"}))
    out = await tool.handler({"prompt": "drive the browser", "host": "dobby"})
    assert (seen[0]["host"], seen[0]["hostStrict"]) == ("dobby", True)
    assert json.loads(out["content"][0]["text"])["data"]["host"] == "dobby"


@pytest.mark.asyncio
async def test_tool_surfaces_a_refused_pin_with_the_valid_hosts():
    seen, tool = _tool_call(None, httpx.Response(409, json={"error": {
        "code": "pinned_host_unavailable",
        "message": "host 'dobby' is at its session cap (4/4); a pinned session is never "
                   "placed on another host or queued. Hosts that can take it now: thready"}}))
    out = await tool.handler({"prompt": "go", "host": "dobby"})
    assert out["is_error"] is True
    text = out["content"][0]["text"]
    assert "pinned_host_unavailable" in text and "thready" in text


def test_tool_schema_and_description_advertise_host():
    from server.assistant.tools import build_tools
    from server.assistant.client import AssistantApi
    api = AssistantApi(base_url="http://edge", token="t", session_id="sess-a",
                       transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    tools = {t.name: t for t in build_tools(api)}
    create = tools["create_session"]
    assert "host" in create.input_schema["properties"]
    assert "host" not in create.input_schema.get("required", [])
    assert "list_hosts" in create.description
    assert "create_session" in tools["list_hosts"].description
