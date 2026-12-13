"""Remote sessions (plan 2026-11-25-remote-sessions-reverse): the sessions-API client, the
listing filter, the event translation, the service (poller, watchers, send, answer, kill
switch, degradation), the edge's live view, the daemon RPC round trip, the HTTP routes and
the ``/ws`` attach — all against a fake claude.ai behind ``httpx.MockTransport``.

The live twin is ``test_remote_sessions_live.py`` (``VIBERPIT_TEST_REMOTE_SESSIONS=1``).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from server.remote_sessions import listing, service as rs
from server.sessions.claude_driver import TYPED_REPLY_NOTE
from server.remote_sessions.client import (KIND_AUTH, KIND_BAD_SHAPE, KIND_HTTP,
                                           KIND_NOT_FOUND, KIND_RATE_LIMITED, KIND_TRANSPORT,
                                           Credentials, SessionsApiClient, UpstreamError)
from server.remote_sessions.translate import RemoteEventTranslator
from server.remote_sessions.view import RESET_CODE, RemoteSessionView, open_in_process

SID = "session_01AbcDEF"
OTHER = "session_02Other"
OWNED = "session_03ViberPit"
CREDS = Credentials(token="sk-secret-token", org_uuid="org-1")


def _iso(seconds_ago: float = 0.0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat() \
        .replace("+00:00", "Z")


def _session(sid: str, **over: Any) -> dict:
    base = {"id": sid, "title": f"title {sid}", "session_status": "running",
            "connection_status": "connected", "environment_kind": "bridge",
            "tags": ["remote-control-repl", "machine-id:m-123"],
            "session_url": f"https://claude.ai/code/{sid}", "updated_at": _iso(),
            "unread": False, "session_context": {"cwd": "/work/repo", "model": "claude-x"}}
    base.update(over)
    return base


# ---------------------------------------------------------------- stream-json fixtures

def _u() -> str:
    return str(uuid.uuid4())


def ev_init() -> dict:
    return {"type": "system", "subtype": "init", "session_id": "cli-1", "model": "claude-x",
            "uuid": _u()}


def ev_prompt(text: str) -> dict:
    return {"type": "user", "uuid": _u(), "session_id": "cli-1", "parent_tool_use_id": None,
            "message": {"role": "user", "content": text}}


def ev_text(text: str, mid: str = "msg_1") -> dict:
    return {"type": "assistant", "uuid": _u(), "session_id": "cli-1",
            "parent_tool_use_id": None,
            "message": {"id": mid, "role": "assistant", "model": "claude-x",
                        "content": [{"type": "text", "text": text}]}}


def ev_tool_use(tool_id: str, name: str = "Bash", tool_input: dict | None = None) -> dict:
    return {"type": "assistant", "uuid": _u(), "session_id": "cli-1",
            "parent_tool_use_id": None,
            "message": {"id": "msg_2", "role": "assistant", "model": "claude-x",
                        "content": [{"type": "tool_use", "id": tool_id, "name": name,
                                     "input": tool_input or {"command": "ls"}}]}}


def ev_can_use_tool(rid: str, tool_id: str, name: str = "Bash",
                    tool_input: dict | None = None) -> dict:
    return {"type": "control_request", "request_id": rid, "uuid": _u(),
            "session_id": SID, "created_at": _iso(),
            "request": {"subtype": "can_use_tool", "tool_name": name,
                        "input": tool_input or {"command": "ls"}, "tool_use_id": tool_id,
                        "display_name": name, "description": "run it"}}


def ev_control_response(rid: str, behavior: str = "allow") -> dict:
    return {"type": "control_response", "uuid": _u(), "session_id": SID,
            "response": {"subtype": "success", "request_id": rid,
                         "response": {"behavior": behavior}}}


def ev_tool_result(tool_id: str) -> dict:
    return {"type": "user", "uuid": _u(), "session_id": "cli-1", "parent_tool_use_id": None,
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tool_id, "content": "ok"}]}}


def ev_result() -> dict:
    return {"type": "result", "subtype": "success", "uuid": _u(), "session_id": "cli-1",
            "duration_ms": 1, "duration_api_ms": 1, "is_error": False, "num_turns": 1,
            "total_cost_usd": 0.0, "usage": {"input_tokens": 1, "output_tokens": 1},
            "result": "done"}


ASK = {"questions": [
    {"header": "Color", "question": "Which color?", "multiSelect": False,
     "options": [{"label": "red"}, {"label": "blue"}]},
    {"header": "Size", "question": "Which size?", "multiSelect": False,
     "options": [{"label": "S"}, {"label": "L"}]}]}


# ---------------------------------------------------------------- fake claude.ai

class FakeApi:
    """The verified sessions API: list + events with ``after_id`` paging (by uuid),
    POST events, get one session (404 once gone), archive and delete (``cse_`` id).
    ``status_for`` forces an HTTP status per (method, path)."""

    def __init__(self) -> None:
        self.sessions: list[dict] = [_session(SID), _session(OTHER), _session(OWNED)]
        self.events: dict[str, list[dict]] = {SID: [ev_init(), ev_prompt("hello"),
                                                    ev_text("Hi there")]}
        self.posted: list[tuple[str, dict]] = []
        self.requests: list[httpx.Request] = []
        self.status_for: dict[tuple[str, str], int] = {}
        self.page_size = 2
        #: Sessions per list page (None: one page). The real API pages 200 at a time,
        #: newest-created first.
        self.list_page_size: int | None = None
        #: Ids POSTed to ``/archive`` and ``cse_`` ids DELETEd (the archive-sync calls).
        self.archived: list[str] = []
        self.deleted: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        forced = self.status_for.get((request.method, path))
        if forced is not None:
            return httpx.Response(forced, json={"type": "error"})
        if path == "/v1/sessions" and request.method == "GET":
            if self.list_page_size is None:
                return httpx.Response(200, json={"data": self.sessions, "first_id": None,
                                                 "last_id": None, "has_more": False})
            after = request.url.params.get("after_id")
            ids = [s["id"] for s in self.sessions]
            start = ids.index(after) + 1 if after in ids else 0
            page = self.sessions[start:start + self.list_page_size]
            return httpx.Response(200, json={
                "data": page, "first_id": page[0]["id"] if page else None,
                "last_id": page[-1]["id"] if page else None,
                "has_more": start + self.list_page_size < len(self.sessions)})
        parts = path.split("/")
        by_id = {s["id"]: s for s in self.sessions}
        if len(parts) == 4 and parts[1:3] == ["v1", "sessions"] and request.method == "GET":
            found = by_id.get(parts[3])
            return httpx.Response(200 if found else 404, json=found or {"type": "error"})
        if len(parts) == 5 and parts[1:3] == ["v1", "sessions"] and parts[4] == "archive" \
                and request.method == "POST":
            found = by_id.get(parts[3])
            if found is None:
                return httpx.Response(404, json={"type": "error"})
            self.archived.append(parts[3])
            found["session_status"] = "archived"
            return httpx.Response(200, json=found)
        if len(parts) == 5 and parts[1:4] == ["v1", "code", "sessions"] \
                and request.method == "DELETE":
            sid = "session_" + parts[4].removeprefix("cse_")
            self.deleted.append(parts[4])
            if not parts[4].startswith("cse_") or sid not in by_id:
                return httpx.Response(404, json={"type": "error"})
            self.sessions = [s for s in self.sessions if s["id"] != sid]
            return httpx.Response(200, json={})
        if len(parts) == 5 and parts[1:3] == ["v1", "sessions"] and parts[4] == "events":
            sid = parts[3]
            if sid not in self.events and sid not in {s["id"] for s in self.sessions}:
                return httpx.Response(404, json={"type": "error"})
            if request.method == "POST":
                body = json.loads(request.content)
                for e in body["events"]:
                    self.posted.append((sid, e))
                return httpx.Response(200, json={"events": body["events"]})
            evs = self.events.setdefault(sid, [])
            after = request.url.params.get("after_id")
            start = 0
            if after:
                ids = [e["uuid"] for e in evs]
                start = ids.index(after) + 1 if after in ids else len(evs)
            page = evs[start:start + self.page_size]
            return httpx.Response(200, json={
                "data": page, "first_id": page[0]["uuid"] if page else None,
                "last_id": page[-1]["uuid"] if page else None,
                "has_more": start + self.page_size < len(evs)})
        return httpx.Response(404, json={"type": "error"})


def _service(api: FakeApi, *, enabled: bool = True, owned: tuple = (
        f"https://claude.ai/code/{OWNED}",), creds: Credentials | None = CREDS,
        **kw: Any) -> rs.RemoteSessionsService:
    client = SessionsApiClient(transport=httpx.MockTransport(api.handler))
    flag = {"on": enabled}
    svc = rs.RemoteSessionsService(
        client=client, accounts=lambda: ["acct"], credentials=lambda a: creds,
        owned_urls=lambda: owned, enabled=lambda: flag["on"],
        watch_poll_s=kw.pop("watch_poll_s", 0.02), poll_s=kw.pop("poll_s", 0.05), **kw)
    svc._test_flag = flag  # type: ignore[attr-defined]
    return svc


async def _until(pred, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.01)


def _types(wires: list[dict]) -> list[str]:
    return [w["type"] for w in wires]


# ================================================================= client

@pytest.mark.asyncio
async def test_client_sends_the_verified_headers_and_never_leaks_the_token() -> None:
    api = FakeApi()
    client = SessionsApiClient(transport=httpx.MockTransport(api.handler))
    out = (await client.list_session_pages(CREDS)).data
    assert [s["id"] for s in out] == [SID, OTHER, OWNED]
    h = api.requests[0].headers
    assert h["authorization"] == "Bearer sk-secret-token"
    assert h["anthropic-beta"] == "ccr-byoc-2025-07-29"
    assert h["anthropic-version"] == "2023-06-01"
    assert h["x-organization-uuid"] == "org-1"
    assert "sk-secret-token" not in repr(CREDS)
    await client.aclose()


@pytest.mark.asyncio
async def test_client_pages_events_by_uuid_after_id() -> None:
    api = FakeApi()
    api.events[SID] += [ev_result()]
    client = SessionsApiClient(transport=httpx.MockTransport(api.handler))
    page = await client.fetch_events(CREDS, SID)
    assert len(page.data) == 4 and page.last_id == api.events[SID][-1]["uuid"]
    assert not page.has_more
    again = await client.fetch_events(CREDS, SID, after_id=page.last_id)
    assert again.data == [] and again.last_id is None
    afters = [r.url.params.get("after_id") for r in api.requests]
    assert afters[0] is None and afters[1] == api.events[SID][1]["uuid"]
    await client.aclose()


@pytest.mark.parametrize("status,kind", [(401, KIND_AUTH), (403, KIND_AUTH),
                                         (404, KIND_NOT_FOUND), (429, KIND_RATE_LIMITED),
                                         (500, KIND_HTTP), (400, KIND_HTTP)])
@pytest.mark.asyncio
async def test_client_maps_statuses_to_kinds(status: int, kind: str) -> None:
    api = FakeApi()
    api.status_for[("GET", "/v1/sessions")] = status
    client = SessionsApiClient(transport=httpx.MockTransport(api.handler))
    with pytest.raises(UpstreamError) as info:
        await client.list_session_pages(CREDS)
    assert info.value.kind == kind and info.value.status == status
    assert "sk-secret-token" not in str(info.value)
    await client.aclose()


@pytest.mark.asyncio
async def test_client_bad_shape_and_transport_failures() -> None:
    async def run(handler) -> UpstreamError:
        client = SessionsApiClient(transport=httpx.MockTransport(handler))
        try:
            with pytest.raises(UpstreamError) as info:
                await client.list_session_pages(CREDS)
            return info.value
        finally:
            await client.aclose()

    assert (await run(lambda r: httpx.Response(200, json={"sessions": []}))).kind == KIND_BAD_SHAPE
    assert (await run(lambda r: httpx.Response(200, text="<html>"))).kind == KIND_BAD_SHAPE

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)
    err = await run(boom)
    assert err.kind == KIND_TRANSPORT and err.detail == "ConnectError"


@pytest.mark.asyncio
async def test_client_refuses_a_session_id_that_could_leave_the_sessions_path() -> None:
    api = FakeApi()
    client = SessionsApiClient(transport=httpx.MockTransport(api.handler))
    for bad in ("../v1/organizations", "session_x/../../y", ""):
        with pytest.raises(UpstreamError):
            await client.post_events(CREDS, bad, [{}])
        with pytest.raises(UpstreamError):
            await client.fetch_events(CREDS, bad)
    assert api.requests == []
    await client.aclose()


@pytest.mark.asyncio
async def test_client_get_archive_and_delete_use_the_verified_endpoints() -> None:
    api = FakeApi()
    client = SessionsApiClient(transport=httpx.MockTransport(api.handler))
    assert (await client.get_session(CREDS, SID))["id"] == SID
    await client.archive_session(CREDS, SID)
    assert api.archived == [SID]
    archive = api.requests[-1]
    assert (archive.method, archive.url.path) == ("POST", f"/v1/sessions/{SID}/archive")
    assert json.loads(archive.content) == {}
    await client.delete_session(CREDS, OWNED)
    delete = api.requests[-1]
    assert (delete.method, delete.url.path) == ("DELETE", "/v1/code/sessions/cse_03ViberPit")
    assert delete.headers["authorization"] == "Bearer sk-secret-token"
    with pytest.raises(UpstreamError) as info:
        await client.get_session(CREDS, OWNED)              # deleted: 404
    assert info.value.kind == KIND_NOT_FOUND
    with pytest.raises(UpstreamError) as info:
        await client.delete_session(CREDS, OWNED)
    assert info.value.kind == KIND_NOT_FOUND
    await client.aclose()


@pytest.mark.asyncio
async def test_client_archive_treats_409_as_already_archived() -> None:
    api = FakeApi()
    api.status_for[("POST", f"/v1/sessions/{SID}/archive")] = 409
    client = SessionsApiClient(transport=httpx.MockTransport(api.handler))
    await client.archive_session(CREDS, SID)                 # no raise
    api.status_for[("POST", f"/v1/sessions/{SID}/archive")] = 500
    with pytest.raises(UpstreamError):
        await client.archive_session(CREDS, SID)
    await client.aclose()


@pytest.mark.asyncio
async def test_client_archive_sync_calls_refuse_ids_that_could_leave_the_path() -> None:
    api = FakeApi()
    client = SessionsApiClient(transport=httpx.MockTransport(api.handler))
    for bad in ("../v1/organizations", "session_x/../../y", "", "cse_abc"):
        for call in (client.get_session, client.archive_session, client.delete_session):
            with pytest.raises(UpstreamError):
                await call(CREDS, bad)
    assert api.requests == []
    await client.aclose()


# ================================================================= listing

def test_listing_keeps_live_remote_control_sessions_only() -> None:
    now = time.time()
    show = listing.summarize(_session(SID), "acct", now=now)
    assert show is not None
    assert show == {"id": SID, "account": "acct", "title": f"title {SID}",
                    "status": "running", "connection": "connected", "machineId": "m-123",
                    "origin": "repl", "project": None, "branch": None, "projects": None,
                    "cwd": "/work/repo", "model": "claude-x",
                    "url": f"https://claude.ai/code/{SID}", "updatedAt": show["updatedAt"],
                    "needsYou": False, "unread": False}
    assert listing.summarize(_session(SID, environment_kind="anthropic_cloud"), "a",
                             now=now) is None
    assert listing.summarize(_session(SID, session_status="archived"), "a", now=now) is None
    recent = listing.summarize(_session(SID, connection_status="disconnected",
                                        updated_at=_iso(60)), "a", now=now)
    assert recent is not None and recent["connection"] == "disconnected"
    assert listing.summarize(_session(SID, connection_status="disconnected",
                                      updated_at=_iso(3600)), "a", now=now) is None
    needs = listing.summarize(_session(SID, session_status="requires_action"), "a", now=now)
    assert needs is not None and needs["needsYou"] is True
    assert listing.summarize({"id": "../x", "environment_kind": "bridge"}, "a", now=now) is None
    assert listing.summarize("garbage", "a", now=now) is None
    odd = listing.summarize(_session(SID, tags="nope", session_context=None, title=7), "a",
                            now=now)
    assert odd is not None and odd["origin"] is None and odd["cwd"] is None and odd["title"] == ""


def test_listing_reads_the_project_from_current_branches() -> None:
    """A bridge session's ``session_context.cwd`` is "" (verified 2026-11-26); its project is
    ``external_metadata.current_branches`` ({owner/repo: branch})."""
    now = time.time()
    one = listing.summarize(_session(SID, session_context={"cwd": ""}, external_metadata={
        "current_branches": {"cairnea/KinDash": "feat/x"}, "model": "claude-opus"}), "a",
        now=now)
    assert one is not None
    assert (one["project"], one["branch"], one["projects"]) == ("cairnea/KinDash", "feat/x",
                                                                None)
    assert one["cwd"] is None  # empty cwd reads as absent
    assert one["model"] == "claude-opus"  # external_metadata.model when the context has none

    many = listing.summarize(_session(SID, external_metadata={"current_branches": {
        "o/a": "main", "o/b": "dev"}}), "a", now=now)
    assert many is not None and many["project"] == "o/a" and many["branch"] == "main"
    assert many["projects"] == [{"repo": "o/a", "branch": "main"},
                                {"repo": "o/b", "branch": "dev"}]

    ext: Any
    for ext in (None, {}, {"current_branches": {}}, {"current_branches": ["o/a"]},
                {"current_branches": "o/a"}, "garbage", {"current_branches": None}):
        none = listing.summarize(_session(SID, external_metadata=ext), "a", now=now)
        assert none is not None
        assert (none["project"], none["branch"], none["projects"]) == (None, None, None)

    odd = listing.summarize(_session(SID, external_metadata={"current_branches": {
        "": "x", "o/a": 7, "o/b": "b"}}), "a", now=now)
    assert odd is not None and odd["project"] == "o/a" and odd["branch"] is None
    assert odd["projects"] == [{"repo": "o/a", "branch": None}, {"repo": "o/b", "branch": "b"}]


def test_listing_excludes_viberpit_owned_sessions_by_url_or_id() -> None:
    owned = listing.owned_keys([f"https://claude.ai/code/{SID}", None, ""])
    assert owned == {SID}
    assert listing.summarize(_session(SID), "a", now=time.time(), owned=owned) is None
    assert listing.summarize(_session(OTHER), "a", now=time.time(), owned=owned) is not None


# ================================================================= translation

def test_translation_renders_prompts_text_tools_and_turn_end() -> None:
    tr = RemoteEventTranslator()
    out: list[dict] = []
    for raw in (ev_init(), ev_prompt("hello"), ev_text("Hi there"), ev_tool_use("tu1"),
                ev_tool_result("tu1"), ev_result()):
        out += tr.feed(raw)
    types = _types(out)
    assert "sessionMeta" in types
    user = next(w for w in out if w["type"] == "user")
    assert user["text"] == "hello" and user["remote"] is True
    assert any(w["type"] == "textDelta" and w["text"] == "Hi there" for w in out)
    assert any(w["type"] == "toolCall" and w["toolId"] == "tu1" for w in out)
    assert any(w["type"] == "toolResult" and w["toolId"] == "tu1" for w in out)
    assert "turnEnd" in types
    states = [w["state"] for w in out if w["type"] == "status"]
    assert states[-1] == "idle" and "in_progress" in states
    assert "rateLimit" not in types


def test_translation_turns_can_use_tool_into_a_permission_card_and_resolves_it() -> None:
    tr = RemoteEventTranslator()
    tr.feed(ev_prompt("go"))
    out = tr.feed(ev_can_use_tool("r1", "tu1"))
    card = next(w for w in out if w["type"] == "permissionRequest")
    assert card["permId"] == "r1" and card["tool"] == "Bash" and card["alwaysAllowed"] is False
    assert card["sessionGrantEffective"] is False
    assert out[-1] == {"type": "status", "state": "waiting_input", "count": 0}
    done = tr.feed(ev_control_response("r1", "deny"))
    res = next(w for w in done if w["type"] == "permissionResolved")
    assert res["permId"] == "r1" and res["allowed"] is False and res["via"] == "claude_app"
    assert tr.pending == {}


def test_translation_marks_viberpit_answers_as_ours() -> None:
    tr = RemoteEventTranslator()
    tr.feed(ev_can_use_tool("r1", "tu1"))
    tr.note_answer("r1", "permission", True)
    res = next(w for w in tr.feed(ev_control_response("r1")) if w["type"] == "permissionResolved")
    assert res["allowed"] is True and "via" not in res


def test_translation_settles_an_ask_the_log_shows_answered_another_way() -> None:
    tr = RemoteEventTranslator()
    tr.feed(ev_can_use_tool("r1", "tu1"))
    out = tr.feed({"type": "control_cancel_request", "request_id": "r1", "uuid": _u()})
    assert any(w["type"] == "permissionResolved" and w["allowed"] is None for w in out)
    tr.feed(ev_can_use_tool("r2", "tu2"))
    out = tr.feed(ev_tool_result("tu2"))
    assert any(w["type"] == "permissionResolved" and w["permId"] == "r2" for w in out)
    tr.feed(ev_can_use_tool("r3", "tu3"))
    out = tr.feed(ev_result())
    assert any(w["type"] == "permissionResolved" and w["permId"] == "r3" for w in out)
    assert tr.pending == {}


def test_translation_turns_ask_user_question_into_question_cards() -> None:
    tr = RemoteEventTranslator()
    out = tr.feed(ev_can_use_tool("r9", "tu9", name="AskUserQuestion", tool_input=ASK))
    qs = [w for w in out if w["type"] == "question"]
    assert [q["questionId"] for q in qs] == ["r9:0", "r9:1"]
    assert qs[0]["options"] == [{"label": "red"}, {"label": "blue"}]
    assert not any(w["type"] == "permissionRequest" for w in out)


def test_translation_never_raises_on_garbage() -> None:
    tr = RemoteEventTranslator()
    for raw in (None, 7, {}, {"type": "assistant"}, {"type": "control_request"},
                {"type": "control_response", "response": "x"}, {"type": "brand_new"}):
        assert isinstance(tr.feed(raw), list)


# ================================================================= service

@pytest.mark.asyncio
async def test_start_polls_without_anyone_listing() -> None:
    """The daemon starts the poller at boot: archive sync must not wait for a viewer."""
    api = FakeApi()
    svc = _service(api)
    svc.start()
    await _until(lambda: any(r.url.path == "/v1/sessions" for r in api.requests))
    assert svc._accounts["acct"].status == "ok"
    await svc.aclose()


@pytest.mark.asyncio
async def test_kill_switch_off_lists_nothing_and_calls_nothing() -> None:
    api = FakeApi()
    svc = _service(api, enabled=False)
    assert await svc.list_sessions() == {"enabled": False, "sessions": [], "accounts": []}
    for call in (svc.open(SID), svc.send_prompt(SID, "x"), svc.answer(SID, "r1")):
        with pytest.raises(rs.RemoteSessionsError) as info:
            await call
        assert info.value.code == rs.DISABLED
    with pytest.raises(rs.RemoteSessionsError):
        svc.touch(SID)
    assert api.requests == []
    await svc.aclose()


@pytest.mark.asyncio
async def test_list_filters_excludes_owned_and_reports_accounts() -> None:
    api = FakeApi()
    api.sessions.append(_session("session_04Cloud", environment_kind="anthropic_cloud"))
    api.sessions.append(_session("session_05Ask", session_status="requires_action"))
    svc = _service(api)
    out = await svc.list_sessions()
    ids = [s["id"] for s in out["sessions"]]
    assert ids[0] == "session_05Ask"          # needs-you first
    assert set(ids) == {SID, OTHER, "session_05Ask"}
    assert out["enabled"] is True and out["accounts"] == [{"account": "acct", "status": "ok"}]
    await svc.aclose()


def _old_archived(n: int) -> list[dict]:
    return [_session(f"session_9Arch{i}", session_status="archived",
                     connection_status="disconnected") for i in range(n)]


def _list_reads(api: FakeApi) -> list[httpx.Request]:
    return [r for r in api.requests if r.url.path == "/v1/sessions"]


@pytest.mark.asyncio
async def test_a_live_session_behind_many_archived_ones_is_still_listed() -> None:
    """The list is newest-CREATED first and archived sessions never leave it, so a
    long-running session drifts deeper as the account is used. It must not fall off the
    end (2026-11-30: 572 sessions on one account hid two running ones at #408 and #466)."""
    api = FakeApi()
    api.list_page_size = 2
    api.sessions = _old_archived(rs.SHALLOW_LIST_PAGES * 2 + 3) + [_session(SID)]
    svc = _service(api)
    out = await svc.list_sessions()
    assert [s["id"] for s in out["sessions"]] == [SID]
    await svc.aclose()


@pytest.mark.asyncio
async def test_between_deep_walks_a_poll_reads_only_the_first_pages_and_keeps_the_tail() -> None:
    api = FakeApi()
    api.list_page_size = 2
    deep_tail = _session(OTHER)
    api.sessions = _old_archived(rs.SHALLOW_LIST_PAGES * 2) + [deep_tail]
    clock = {"t": 1000.0}
    svc = _service(api, clock=lambda: clock["t"])
    await svc.refresh()                          # first pass: walks to the end
    deep_reads = len(_list_reads(api))
    assert deep_reads == rs.SHALLOW_LIST_PAGES + 1
    # A new session is created (it lands on page 1) before the next shallow poll.
    api.sessions.insert(0, _session(SID))
    clock["t"] += 1.0
    svc._accounts["acct"].next_at = 0.0
    await svc.refresh()
    assert len(_list_reads(api)) - deep_reads == rs.SHALLOW_LIST_PAGES   # shallow
    assert {s["id"] for s in (await svc.list_sessions())["sessions"]} == {SID, OTHER}
    # The tail session is archived; the next deep walk drops it.
    deep_tail["session_status"] = "archived"
    clock["t"] += rs.DEEP_LIST_S
    svc._accounts["acct"].next_at = 0.0
    await svc.refresh()
    assert {s["id"] for s in (await svc.list_sessions())["sessions"]} == {SID}
    await svc.aclose()


@pytest.mark.asyncio
async def test_an_account_without_a_login_is_skipped_not_an_error() -> None:
    api = FakeApi()
    svc = _service(api, creds=None)
    out = await svc.list_sessions()
    assert out["sessions"] == [] and out["accounts"] == [{"account": "acct", "status": "no_login"}]
    assert api.requests == []
    await svc.aclose()


@pytest.mark.asyncio
async def test_list_failures_back_off_and_log_once_per_condition(caplog) -> None:
    api = FakeApi()
    api.status_for[("GET", "/v1/sessions")] = 500
    svc = _service(api, poll_s=0.01)
    with caplog.at_level(logging.WARNING, logger="server.remote_sessions.service"):
        out = await svc.list_sessions()
        assert out["accounts"] == [{"account": "acct", "status": "error:http"}]
        n = len(api.requests)
        await asyncio.sleep(0.1)
        # Backed off: 0.01 * 2**failures, not one call per tick; logged once.
        assert len(api.requests) - n <= 4
    warnings = [r for r in caplog.records if "listing acct failed" in r.getMessage()]
    assert len(warnings) == 1
    del api.status_for[("GET", "/v1/sessions")]
    svc._accounts["acct"].next_at = 0.0
    await svc.refresh()
    assert (await svc.list_sessions())["accounts"][0]["status"] == "ok"
    await svc.aclose()


@pytest.mark.asyncio
async def test_open_snapshots_history_then_streams_new_events_in_process() -> None:
    api = FakeApi()
    svc = _service(api)
    view = await open_in_process(svc, SID)
    assert "textDelta" in _types(view.snapshot) and "user" in _types(view.snapshot)
    assert all("_remote" not in w for w in view.snapshot)
    got: list[dict] = []

    async def consume() -> None:
        async for e in view.events():
            got.append(e.to_wire())

    task = asyncio.create_task(consume())
    api.events[SID] += [ev_text("second", mid="msg_9"), ev_result()]
    await _until(lambda: any(w.get("text") == "second" for w in got))
    await _until(lambda: "turnEnd" in _types(got))
    # The live stream never repeats what the snapshot had.
    assert not any(w.get("text") == "Hi there" for w in got)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert svc._local == {}               # the view released its subscription
    await svc.aclose()


@pytest.mark.asyncio
async def test_open_refuses_unknown_owned_and_bad_ids() -> None:
    api = FakeApi()
    svc = _service(api)
    for sid in ("session_99Nope", OWNED, "../../x"):
        with pytest.raises(rs.RemoteSessionsError) as info:
            await svc.open(sid)
        assert info.value.code == rs.NOT_FOUND
    # Background sync reads the listed sessions; never the refused ids.
    assert not any("99Nope" in r.url.path or OWNED in r.url.path for r in api.requests)
    await svc.aclose()


@pytest.mark.asyncio
async def test_one_watcher_per_session_and_it_stops_without_viewers() -> None:
    """A session outside the warm set (``max_warm=0``) is watched only while viewed."""
    api = FakeApi()
    svc = _service(api, max_warm=0)
    a, b = await asyncio.gather(svc.open(SID), svc.open(SID))
    assert a["epoch"] == b["epoch"] == 1 and list(svc._watchers) == [SID]
    svc._watchers[SID].touched_at -= rs.LEASE_S + 1
    await _until(lambda: SID not in svc._watchers)
    with pytest.raises(rs.RemoteSessionsError) as info:
        svc.touch(SID)
    assert info.value.code == rs.NOT_WATCHED
    again = await svc.open(SID)
    assert again["epoch"] == 2 and again["head"] > a["head"]
    await svc.aclose()


@pytest.mark.asyncio
async def test_send_prompt_posts_the_verified_user_event() -> None:
    api = FakeApi()
    svc = _service(api)
    await svc.list_sessions()
    assert await svc.send_prompt(SID, "do it") == {"ok": True, "account": "acct"}
    sid, event = api.posted[-1]
    assert sid == SID
    assert event["type"] == "user" and event["session_id"] == SID
    assert event["parent_tool_use_id"] is None
    assert event["message"] == {"role": "user", "content": "do it"}
    uuid.UUID(event["uuid"])
    for bad in ("", "   ", None, 5):
        with pytest.raises(rs.RemoteSessionsError) as info:
            await svc.send_prompt(SID, bad)
        assert info.value.code == rs.BAD_REQUEST
    await svc.aclose()


@pytest.mark.asyncio
async def test_send_failures_degrade_to_unavailable_or_not_found() -> None:
    api = FakeApi()
    svc = _service(api)
    await svc.list_sessions()
    api.status_for[("POST", f"/v1/sessions/{SID}/events")] = 503
    with pytest.raises(rs.RemoteSessionsError) as info:
        await svc.send_prompt(SID, "x")
    assert info.value.code == rs.UNAVAILABLE and "sk-secret" not in str(info.value)
    api.status_for[("POST", f"/v1/sessions/{SID}/events")] = 404
    with pytest.raises(rs.RemoteSessionsError) as info:
        await svc.send_prompt(SID, "x")
    assert info.value.code == rs.NOT_FOUND
    await svc.aclose()


@pytest.mark.asyncio
async def test_archive_remote_archives_upstream_and_leaves_the_list_at_once() -> None:
    api = FakeApi()
    svc = _service(api)
    await svc.list_sessions()
    await _until(lambda: SID in svc._watchers)
    watcher = svc._watchers[SID]
    assert await svc.archive_remote(SID) == {"ok": True, "account": "acct"}
    assert api.archived == [SID]
    assert SID not in {s["id"] for s in (await svc.list_sessions())["sessions"]}
    assert SID not in svc._watchers and watcher.retired
    # The next read sees it archived upstream: still not listed.
    await svc.refresh()
    assert SID not in {s["id"] for s in (await svc.list_sessions())["sessions"]}
    await svc.aclose()


@pytest.mark.asyncio
async def test_delete_remote_deletes_the_cse_id_and_leaves_the_list_at_once() -> None:
    api = FakeApi()
    svc = _service(api)
    await svc.list_sessions()
    assert await svc.delete_remote(OTHER) == {"ok": True, "account": "acct"}
    assert api.deleted == ["cse_" + OTHER.removeprefix("session_")]
    assert OTHER not in {s["id"] for s in (await svc.list_sessions())["sessions"]}
    assert OTHER not in svc._watchers
    await svc.refresh()
    assert OTHER not in {s["id"] for s in (await svc.list_sessions())["sessions"]}
    await svc.aclose()


@pytest.mark.asyncio
async def test_archive_and_delete_refuse_owned_unknown_bad_ids_and_a_disabled_switch() -> None:
    api = FakeApi()
    svc = _service(api)
    await svc.list_sessions()
    for call in (svc.archive_remote, svc.delete_remote):
        for sid in (OWNED, "session_99Nope", "../../x"):
            with pytest.raises(rs.RemoteSessionsError) as info:
                await call(sid)
            assert info.value.code == rs.NOT_FOUND
    assert api.archived == [] and api.deleted == []
    svc._test_flag["on"] = False  # type: ignore[attr-defined]
    for call in (svc.archive_remote, svc.delete_remote):
        with pytest.raises(rs.RemoteSessionsError) as info:
            await call(SID)
        assert info.value.code == rs.DISABLED
    await svc.aclose()


@pytest.mark.asyncio
async def test_archive_and_delete_failures_map_like_a_send() -> None:
    api = FakeApi()
    svc = _service(api)
    await svc.list_sessions()
    api.status_for[("POST", f"/v1/sessions/{SID}/archive")] = 503
    with pytest.raises(rs.RemoteSessionsError) as info:
        await svc.archive_remote(SID)
    assert info.value.code == rs.UNAVAILABLE and "sk-secret" not in str(info.value)
    assert SID in {s["id"] for s in (await svc.list_sessions())["sessions"]}   # kept
    cse = "/v1/code/sessions/cse_" + OTHER.removeprefix("session_")
    api.status_for[("DELETE", cse)] = 401
    with pytest.raises(rs.RemoteSessionsError) as info:
        await svc.delete_remote(OTHER)
    assert info.value.code == rs.UNAVAILABLE
    # Already gone upstream: a delete succeeds, an archive says NOT_FOUND; both drop it.
    api.status_for[("DELETE", cse)] = 404
    assert await svc.delete_remote(OTHER) == {"ok": True, "account": "acct"}
    api.status_for[("POST", f"/v1/sessions/{SID}/archive")] = 404
    with pytest.raises(rs.RemoteSessionsError) as info:
        await svc.archive_remote(SID)
    assert info.value.code == rs.NOT_FOUND
    assert not {SID, OTHER} & {s["id"] for s in svc._summaries()}
    await svc.aclose()


@pytest.mark.asyncio
async def test_archive_without_a_login_is_unavailable() -> None:
    api = FakeApi()
    svc = _service(api)
    await svc.list_sessions()
    svc._credentials_fn = lambda account: None
    with pytest.raises(rs.RemoteSessionsError) as info:
        await svc.archive_remote(SID)
    assert info.value.code == rs.UNAVAILABLE and api.archived == []
    await svc.aclose()


@pytest.mark.asyncio
async def test_answer_permission_posts_the_verified_control_response() -> None:
    api = FakeApi()
    api.events[SID] += [ev_tool_use("tu1"), ev_can_use_tool("r1", "tu1")]
    svc = _service(api)
    snap = await svc.open(SID)
    assert "permissionRequest" in _types(snap["events"])
    out = await svc.answer(SID, "r1", decision="allow")
    assert out == {"ok": True, "sent": True, "account": "acct", "kind": "permission"}
    _, event = api.posted[-1]
    assert event["type"] == "control_response" and event["session_id"] == SID
    assert event["response"] == {"subtype": "success", "request_id": "r1", "response": {
        "behavior": "allow", "updatedInput": {"command": "ls"}, "tool_name": "Bash"}}
    # Our POST lands in the log; the card resolves as ours.
    api.events[SID].append({"uuid": _u(), "session_id": SID, **event})
    await _until(lambda: any(w["type"] == "permissionResolved" for w in svc._watchers[SID].log))
    res = next(w for w in svc._watchers[SID].log if w["type"] == "permissionResolved")
    assert res["allowed"] is True and "via" not in res
    with pytest.raises(rs.RemoteSessionsError) as info:
        await svc.answer(SID, "r1", decision="allow")
    assert info.value.code == rs.ASK_NOT_PENDING
    await svc.aclose()


@pytest.mark.asyncio
async def test_answer_deny_carries_the_note_or_a_default() -> None:
    api = FakeApi()
    api.events[SID] += [ev_can_use_tool("r1", "tu1"), ev_can_use_tool("r2", "tu2")]
    svc = _service(api)
    await svc.open(SID)
    await svc.answer(SID, "r1", decision="deny", message="  not that  ")
    assert api.posted[-1][1]["response"]["response"] == {"behavior": "deny",
                                                         "message": "not that"}
    await svc.answer(SID, "r2", decision="deny")
    assert api.posted[-1][1]["response"]["response"]["message"] == rs.DENY_MESSAGE
    with pytest.raises(rs.RemoteSessionsError) as info:
        await svc.answer(SID, "r9", decision="allow")
    assert info.value.code == rs.ASK_NOT_PENDING
    await svc.aclose()


@pytest.mark.asyncio
async def test_answer_question_waits_for_every_question_then_sends_once() -> None:
    api = FakeApi()
    api.events[SID] += [ev_can_use_tool("rq", "tuq", name="AskUserQuestion", tool_input=ASK)]
    svc = _service(api)
    await svc.open(SID)
    first = await svc.answer(SID, "rq:0", selected=["red"])
    assert first["sent"] is False and api.posted == []
    with pytest.raises(rs.RemoteSessionsError) as info:
        await svc.answer(SID, "rq:1", selected=[])
    assert info.value.code == rs.BAD_REQUEST
    second = await svc.answer(SID, "rq:1", selected=["my own"], mode="freeform")
    assert second == {"ok": True, "sent": True, "account": "acct", "kind": "question"}
    inner = api.posted[-1][1]["response"]["response"]
    assert inner["behavior"] == "deny"
    assert inner["message"].splitlines() == [
        "[User answered via the question UI]",
        "- Which color? → red",
        "- Which size? → (in their own words) my own",
        TYPED_REPLY_NOTE]
    await svc.aclose()


@pytest.mark.asyncio
async def test_answer_without_an_open_watcher_is_refused() -> None:
    svc = _service(FakeApi())
    with pytest.raises(rs.RemoteSessionsError) as info:
        await svc.answer(SID, "r1", decision="allow")
    assert info.value.code == rs.NOT_WATCHED
    await svc.aclose()


@pytest.mark.asyncio
async def test_a_session_that_vanishes_ends_its_watch_with_an_error_frame() -> None:
    api = FakeApi()
    svc = _service(api)
    await svc.open(SID)
    api.status_for[("GET", f"/v1/sessions/{SID}/events")] = 404
    await _until(lambda: SID not in svc._watchers)
    assert api.requests  # and the service is still usable
    assert (await svc.list_sessions())["enabled"] is True
    await svc.aclose()


@pytest.mark.asyncio
async def test_watch_errors_back_off_and_recover(caplog) -> None:
    api = FakeApi()
    svc = _service(api)
    await svc.open(SID)
    api.status_for[("GET", f"/v1/sessions/{SID}/events")] = 500
    with caplog.at_level(logging.WARNING, logger="server.remote_sessions.service"):
        await asyncio.sleep(0.3)
    logged = [r for r in caplog.records if f"reading session {SID}" in r.getMessage()]
    assert len(logged) == 1
    del api.status_for[("GET", f"/v1/sessions/{SID}/events")]
    api.events[SID].append(ev_text("back", mid="msg_b"))
    svc._watchers[SID].touched_at = time.monotonic()
    await _until(lambda: any(w.get("text") == "back" for w in svc._watchers[SID].log),
                 timeout=5.0)
    await svc.aclose()


@pytest.mark.asyncio
async def test_turning_the_kill_switch_off_stops_watchers() -> None:
    api = FakeApi()
    svc = _service(api)
    await svc.open(SID)
    await _until(lambda: OTHER in svc._watchers)          # a warm background watcher too
    svc._test_flag["on"] = False  # type: ignore[attr-defined]
    await _until(lambda: not svc._watchers)
    n = len(api.requests)
    await asyncio.sleep(0.15)
    assert len(api.requests) == n                        # nothing runs while off
    await svc.aclose()


# ================================================================= background sync

def _event_reads(api: FakeApi, sid: str) -> list[httpx.Request]:
    return [r for r in api.requests
            if r.method == "GET" and r.url.path == f"/v1/sessions/{sid}/events"]


def _idle_api() -> FakeApi:
    """Two listed sessions claude.ai reports idle (no busy polling)."""
    api = FakeApi()
    api.sessions = [_session(SID, session_status="idle"),
                    _session(OTHER, session_status="idle")]
    return api


@pytest.mark.asyncio
async def test_first_listing_warms_every_listed_session_and_reports_it_synced() -> None:
    api = _idle_api()
    svc = _service(api)
    first = await svc.list_sessions()
    assert {s["id"] for s in first["sessions"]} == {SID, OTHER}
    await _until(lambda: all(svc._watchers.get(s) is not None and svc._watchers[s].caught_up
                             for s in (SID, OTHER)))
    w = svc._watchers[SID]
    assert any(e.get("text") == "Hi there" for e in w.log)
    assert w.publishing is False and w.touched_at == float("-inf")   # no viewer
    listed = {s["id"]: s for s in (await svc.list_sessions())["sessions"]}
    assert listed[SID]["synced"] is True and listed[SID]["lastSyncedAt"].endswith("Z")
    await svc.aclose()


@pytest.mark.asyncio
async def test_an_unchanged_updated_at_reads_nothing_and_an_advanced_one_reads_after_id() -> None:
    api = _idle_api()
    svc = _service(api)
    await svc.list_sessions()
    await _until(lambda: SID in svc._watchers and svc._watchers[SID].caught_up)
    n = len(_event_reads(api, SID))
    await asyncio.sleep(0.4)                       # ~8 list polls, updatedAt unchanged
    assert len(_event_reads(api, SID)) == n
    last = svc._watchers[SID].last_id
    api.events[SID].append(ev_text("while away", mid="msg_w"))
    api.sessions[0]["updated_at"] = _iso(-5)       # claude.ai bumps updatedAt
    await _until(lambda: any(e.get("text") == "while away" for e in svc._watchers[SID].log))
    reads = _event_reads(api, SID)[n:]
    assert reads and reads[0].url.params.get("after_id") == last   # incremental, not full
    await asyncio.sleep(0.3)
    assert len(_event_reads(api, SID)) == n + len(reads)          # and quiet again
    await svc.aclose()


@pytest.mark.asyncio
async def test_a_connected_working_session_is_polled_at_the_busy_cadence() -> None:
    api = FakeApi()                                # SID and OTHER are "running"
    api.sessions = [_session(SID), _session(OTHER, connection_status="disconnected")]
    svc = _service(api, busy_poll_s=0.1)
    await svc.list_sessions()
    await _until(lambda: SID in svc._watchers and svc._watchers[SID].caught_up
                 and OTHER in svc._watchers and svc._watchers[OTHER].caught_up)
    n, m = len(_event_reads(api, SID)), len(_event_reads(api, OTHER))
    await asyncio.sleep(0.55)
    busy = len(_event_reads(api, SID)) - n
    assert 3 <= busy <= 7                          # ~every 0.1 s, not every 0.02 s
    # Disconnected: read once (caught up), then left alone — its updatedAt stands still.
    assert len(_event_reads(api, OTHER)) == m
    await svc.aclose()


@pytest.mark.asyncio
async def test_a_viewer_gets_the_fast_cadence_until_its_lease_lapses() -> None:
    api = _idle_api()
    published: list[str] = []
    released: list[str] = []

    async def publish(stream: str, event: dict) -> None:
        published.append(stream)

    svc = _service(api)
    svc.set_publisher(publish, released.append)
    await svc.list_sessions()
    await _until(lambda: SID in svc._watchers and svc._watchers[SID].caught_up)
    assert published == []                         # background reads feed no viewer stream
    n = len(_event_reads(api, SID))
    await svc.open(SID)
    await asyncio.sleep(0.3)
    assert len(_event_reads(api, SID)) - n >= 5    # every watch_poll_s (0.02 s)
    api.events[SID].append(ev_text("live", mid="msg_l"))
    await _until(lambda: rs.stream_id(SID) in published)
    svc._watchers[SID].touched_at -= rs.LEASE_S + 1
    await _until(lambda: rs.stream_id(SID) in released)
    w = svc._watchers[SID]                          # still warm, same epoch
    assert w.publishing is False and w.epoch == 1
    with pytest.raises(rs.RemoteSessionsError) as info:
        svc.touch(SID)                             # a lapsed view must re-open
    assert info.value.code == rs.NOT_WATCHED
    await asyncio.sleep(0.05)
    k = len(_event_reads(api, SID))
    await asyncio.sleep(0.3)
    assert len(_event_reads(api, SID)) == k        # back to background: quiet
    await svc.aclose()


@pytest.mark.asyncio
async def test_open_serves_the_warm_snapshot_without_a_full_read() -> None:
    api = _idle_api()
    svc = _service(api)
    await svc.list_sessions()
    await _until(lambda: SID in svc._watchers and svc._watchers[SID].caught_up)
    n = len(api.requests)
    snap = await svc.open(SID)
    assert snap["epoch"] == 1
    assert [e.get("text") for e in snap["events"] if e["type"] == "textDelta"] == ["Hi there"]
    assert snap["head"] == snap["events"][-1]["_remote"]["seq"]
    await asyncio.sleep(0.1)
    # Every read after the open continues from the cursor: none restarts the log.
    later = [r for r in api.requests[n:] if r.url.path.endswith("/events")]
    assert later and all(r.url.params.get("after_id") for r in later)
    await svc.aclose()


@pytest.mark.asyncio
async def test_a_cold_open_snapshots_its_catch_up_without_publishing_it() -> None:
    api = FakeApi()
    published: list[str] = []

    async def publish(stream: str, event: dict) -> None:
        published.append(stream)

    svc = _service(api)
    svc.set_publisher(publish, lambda _s: None)
    snap = await svc.open(SID)                     # never warmed: the first read is the open's
    assert snap["events"]                          # the history is in the snapshot ...
    assert published == []                         # ... and not also burst onto the stream
    api.events[SID].append(ev_text("live", mid="msg_l"))
    await _until(lambda: rs.stream_id(SID) in published)   # later events still stream
    await svc.aclose()


@pytest.mark.asyncio
async def test_the_warm_set_is_capped_most_recently_updated_first(caplog) -> None:
    api = FakeApi()
    ids = [f"session_0{i}Cap" for i in range(5)]
    api.sessions = [_session(sid, session_status="idle", updated_at=_iso(60 * i))
                    for i, sid in enumerate(ids)]
    svc = _service(api, max_warm=2)
    with caplog.at_level(logging.INFO, logger="server.remote_sessions.service"):
        out = await svc.list_sessions()
        await asyncio.sleep(0.2)                   # several list polls
    assert len(out["sessions"]) == 5               # the listing itself is not capped
    assert set(svc._watchers) == set(ids[:2])
    capped = [r for r in caplog.records if "background sync keeps the 2" in r.getMessage()]
    assert len(capped) == 1
    # Opening one outside the set still works; it is watched only while viewed.
    snap = await svc.open(ids[4])
    assert snap["epoch"] == 1 and svc._watchers[ids[4]].warm is False
    await svc.aclose()


@pytest.mark.asyncio
async def test_a_session_leaving_the_listing_archiving_or_404ing_stops_its_watcher() -> None:
    api = _idle_api()
    third = "session_06Third"
    api.sessions.append(_session(third, session_status="idle"))
    svc = _service(api)
    await svc.list_sessions()
    await _until(lambda: {SID, OTHER, third} <= set(svc._watchers))
    api.sessions = [s for s in api.sessions if s["id"] != OTHER]          # left the listing
    api.sessions[0]["session_status"] = "archived"                         # SID archived
    await _until(lambda: OTHER not in svc._watchers and SID not in svc._watchers)
    api.status_for[("GET", f"/v1/sessions/{third}/events")] = 404          # gone upstream
    api.sessions[-1]["updated_at"] = _iso(-5)
    await _until(lambda: third not in svc._watchers)
    n = len(_event_reads(api, third))
    await asyncio.sleep(0.3)                       # still listed, but not re-warmed
    assert len(_event_reads(api, third)) == n and third not in svc._watchers
    await svc.aclose()


@pytest.mark.asyncio
async def test_initial_catch_up_is_paced() -> None:
    api = FakeApi()
    ids = [f"session_0{i}Pace" for i in range(5)]
    api.sessions = [_session(sid, session_status="idle") for sid in ids]
    for sid in ids:
        api.events[sid] = [ev_init(), ev_prompt("p"), ev_text("t")]
    inflight = {"now": 0, "max": 0}
    starts: list[float] = []
    inner = api.handler

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events") and not request.url.params.get("after_id"):
            # The grant stamp (``_catchup_next_at`` = grant + stagger), not the handler's
            # own clock: concurrency=1, so it is this request's grant, free of httpx
            # dispatch jitter.
            starts.append(svc._catchup_next_at - 0.08)
            inflight["now"] += 1
            inflight["max"] = max(inflight["max"], inflight["now"])
            try:
                await asyncio.sleep(0.03)
                return inner(request)
            finally:
                inflight["now"] -= 1
        return inner(request)

    client = SessionsApiClient(transport=httpx.MockTransport(handler))
    svc = rs.RemoteSessionsService(
        client=client, accounts=lambda: ["acct"], credentials=lambda a: CREDS,
        enabled=lambda: True, poll_s=0.05, watch_poll_s=0.02,
        catchup_concurrency=1, catchup_stagger_s=0.08)
    await svc.list_sessions()
    await _until(lambda: all(svc._watchers.get(s) is not None and svc._watchers[s].caught_up
                             for s in ids), timeout=5.0)
    assert len(starts) == 5 and inflight["max"] == 1
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    # Grants are stamped by the service's own clock and each waits for the previous
    # stagger to elapse, so consecutive grants are >= 0.08 apart by construction.
    # Unstaggered, concurrency=1 alone would space them ~0.03 (the handler's sleep).
    assert min(gaps) >= 0.08 - 1e-9
    await svc.aclose()


@pytest.mark.asyncio
async def test_a_viewer_jumps_the_catch_up_queue() -> None:
    api = _idle_api()
    svc = _service(api, catchup_concurrency=1, catchup_stagger_s=30.0)
    await svc.list_sessions()
    await _until(lambda: sum(w.caught_up for w in svc._watchers.values()) == 1)
    waiting = next(s for s, w in svc._watchers.items() if not w.caught_up)
    if waiting == SID:
        snap = await asyncio.wait_for(svc.open(SID), 2.0)    # not 30 s behind the stagger
        assert any(e.get("text") == "Hi there" for e in snap["events"])
    else:
        snap = await asyncio.wait_for(svc.open(OTHER), 2.0)
        assert svc._watchers[OTHER].caught_up
    await svc.aclose()


@pytest.mark.asyncio
async def test_a_rate_limit_on_events_holds_the_accounts_background_reads() -> None:
    api = FakeApi()
    api.sessions = [_session(SID, session_status="idle")]
    api.status_for[("GET", f"/v1/sessions/{SID}/events")] = 429
    svc = _service(api)
    await svc.list_sessions()
    await _until(lambda: svc._accounts["acct"].events_hold_until > 0)
    n = len(_event_reads(api, SID))
    await asyncio.sleep(0.03)
    assert len(_event_reads(api, SID)) <= n + 1
    assert svc._watchers[SID].failures >= 1
    await svc.aclose()


# ================================================================= archive / delete sync

OWNED_URL = f"https://claude.ai/code/{OWNED}"


def _sync_service(api: FakeApi, *, live: list | None = None, retired: list | None = None,
                  sync: bool = True, **kw: Any) -> tuple[rs.RemoteSessionsService, list]:
    """A service whose every refresh is a complete deep walk (the clock jumps past
    ``DEEP_LIST_S``); ``calls`` records ``archive_owned(vp_id, how, key)``."""
    calls: list[tuple[str, str, str]] = []
    clock = {"t": 1000.0}
    flag = {"sync": sync}

    async def archive_owned(vp_id: str, how: str, key: str) -> None:
        calls.append((vp_id, how, key))

    async def retired_urls() -> list:
        return list(retired or [])

    svc = _service(api, clock=lambda: clock["t"],
                   owned_live=lambda: list(live if live is not None
                                           else [("vp-1", "acct", OWNED_URL)]),
                   archive_owned=archive_owned, retired_urls=retired_urls,
                   archive_sync_enabled=lambda: flag["sync"], **kw)
    svc._test_clock = clock  # type: ignore[attr-defined]
    svc._test_sync = flag  # type: ignore[attr-defined]
    return svc, calls


async def _tick(svc: rs.RemoteSessionsService, *, deep: bool = True) -> None:
    clock = svc._test_clock  # type: ignore[attr-defined]
    clock["t"] += rs.DEEP_LIST_S if deep else 1.0
    state = svc._accounts.get("acct")
    if state is not None:
        state.next_at = 0.0
    await svc.refresh()


def _owned_raw(api: FakeApi) -> dict:
    return next(s for s in api.sessions if s["id"] == OWNED)


def _gets(api: FakeApi, sid: str) -> list[httpx.Request]:
    return [r for r in api.requests if r.method == "GET" and r.url.path == f"/v1/sessions/{sid}"]


@pytest.mark.asyncio
async def test_sync_archives_here_what_the_claude_app_archived_after_two_refreshes(caplog) -> None:
    api = FakeApi()
    svc, calls = _sync_service(api)
    await _tick(svc)
    assert calls == []
    _owned_raw(api).update(session_status="archived", connection_status="connected")
    with caplog.at_level(logging.INFO, logger="server.remote_sessions.service"):
        await _tick(svc)
        assert calls == []                    # one sighting is not enough
        await _tick(svc)
        assert calls == [("vp-1", "archived", OWNED)]
        await _tick(svc)
        await _tick(svc)
    assert calls == [("vp-1", "archived", OWNED)]     # once per key
    assert any("vp-1 was archived in the Claude app" in r.getMessage()
               and r.levelno == logging.INFO for r in caplog.records)
    await svc.aclose()


@pytest.mark.asyncio
async def test_sync_ignores_a_self_archive_at_cli_exit_and_a_single_sighting() -> None:
    api = FakeApi()
    svc, calls = _sync_service(api)
    # A CLI that exits cleanly archives its own bridge session: disconnected.
    _owned_raw(api).update(session_status="archived", connection_status="disconnected")
    for _ in range(4):
        await _tick(svc)
    assert calls == []
    # archived+connected once, then the CLI exits (disconnected): never two in a row.
    _owned_raw(api).update(connection_status="connected")
    await _tick(svc)
    _owned_raw(api).update(connection_status="disconnected")
    await _tick(svc)
    await _tick(svc)
    assert calls == []
    await svc.aclose()


@pytest.mark.asyncio
async def test_sync_archives_here_what_the_claude_app_deleted() -> None:
    api = FakeApi()
    svc, calls = _sync_service(api)
    await _tick(svc)                                   # seen in a listing
    assert _gets(api, OWNED) == []
    api.sessions = [s for s in api.sessions if s["id"] != OWNED]
    await _tick(svc)
    assert calls == [] and len(_gets(api, OWNED)) == 1     # confirmed 404, not yet acted
    await _tick(svc)
    assert calls == [("vp-1", "deleted", OWNED)]
    n = len(_gets(api, OWNED))
    await _tick(svc)
    assert calls == [("vp-1", "deleted", OWNED)]
    assert len(_gets(api, OWNED)) == n                 # an acted-on key is not re-checked
    await svc.aclose()


@pytest.mark.asyncio
async def test_sync_never_acts_on_a_session_it_never_saw_or_cannot_confirm_gone() -> None:
    api = FakeApi()
    api.sessions = [s for s in api.sessions if s["id"] != OWNED]
    svc, calls = _sync_service(api)
    for _ in range(3):
        await _tick(svc)
    assert calls == [] and _gets(api, OWNED) == []       # never listed: not "missing"
    api.sessions.append(_session(OWNED))
    await _tick(svc)
    api.sessions = [s for s in api.sessions if s["id"] != OWNED]
    api.status_for[("GET", f"/v1/sessions/{OWNED}")] = 500
    for _ in range(3):
        await _tick(svc)
    assert calls == [] and len(_gets(api, OWNED)) == 3    # checked each round, no action
    api.status_for[("GET", f"/v1/sessions/{OWNED}")] = 200   # the list just lagged
    for _ in range(3):
        await _tick(svc)
    assert calls == []
    await svc.aclose()


@pytest.mark.asyncio
async def test_sync_only_watches_live_owned_sessions_of_the_listed_account() -> None:
    api = FakeApi()
    _owned_raw(api).update(session_status="archived", connection_status="connected")
    for live in ([], [("vp-1", "other-acct", OWNED_URL)], [("vp-1", "acct", None)]):
        svc, calls = _sync_service(api, live=live)
        for _ in range(3):
            await _tick(svc)
        assert calls == []
        await svc.aclose()


@pytest.mark.asyncio
async def test_sync_off_acts_on_nothing_and_calls_nothing_extra() -> None:
    api = FakeApi()
    svc, calls = _sync_service(api, sync=False, retired=[f"https://claude.ai/code/{SID}"])
    _owned_raw(api).update(session_status="archived", connection_status="connected")
    for _ in range(3):
        await _tick(svc)
    api.sessions = [s for s in api.sessions if s["id"] != OWNED]
    for _ in range(3):
        await _tick(svc)
    await svc.retire_deleted("acct", f"https://claude.ai/code/{OTHER}")
    assert calls == [] and api.archived == [] and api.deleted == []
    assert _gets(api, OWNED) == []
    await svc.aclose()


@pytest.mark.asyncio
async def test_an_archive_callback_failure_is_logged_once_contained_and_retried(caplog) -> None:
    api = FakeApi()
    _owned_raw(api).update(session_status="archived", connection_status="connected")

    tried: list[str] = []
    down = {"on": True}

    async def flaky(vp_id: str, how: str, key: str) -> None:
        tried.append(vp_id)
        if down["on"]:
            raise RuntimeError("db down")

    svc, _ = _sync_service(api)
    svc._archive_owned_fn = flaky
    with caplog.at_level(logging.INFO, logger="server.remote_sessions.service"):
        for _ in range(4):
            await _tick(svc)
        assert tried == ["vp-1"] * 3 and svc._accounts["acct"].status == "ok"
        down["on"] = False
        await _tick(svc)
        await _tick(svc)
    assert tried == ["vp-1"] * 4                     # retried until it lands, then done
    failures = [r for r in caplog.records
                if "archiving vp-1 here failed (RuntimeError)" in r.getMessage()]
    assert len(failures) == 1
    await svc.aclose()


@pytest.mark.asyncio
async def test_deleting_a_stale_ghost_never_archives_the_running_session() -> None:
    """The record's url can name an OLD bridge (a new CLI whose enable failed keeps it).
    Deleting that ghost in the Claude app must not archive the live ViberPit session:
    only a fresh connected, unarchived sighting makes a key 'seen'."""
    api = FakeApi()
    svc, calls = _sync_service(api)
    for state in (("archived", "disconnected"), ("idle", "disconnected")):
        api.sessions = [s for s in api.sessions if s["id"] != OWNED] + [_session(OWNED)]
        _owned_raw(api).update(session_status=state[0], connection_status=state[1])
        svc._accounts.pop("acct", None)
        await _tick(svc)
        api.sessions = [s for s in api.sessions if s["id"] != OWNED]   # deleted (ghost)
        for _ in range(3):
            await _tick(svc)
        assert calls == [] and _gets(api, OWNED) == []
    await svc.aclose()


@pytest.mark.asyncio
async def test_deleting_a_copy_whose_cli_already_left_never_archives_the_session() -> None:
    """Seen connected, then its CLI exits (archived + disconnected: idle teardown, or a
    new CLI whose enable failed left the url stale). Deleting that copy in the Claude app
    afterwards must not archive the ViberPit session."""
    api = FakeApi()
    svc, calls = _sync_service(api)
    await _tick(svc)                                            # connected: seen
    _owned_raw(api).update(session_status="archived", connection_status="disconnected")
    await _tick(svc)                                            # its CLI left
    api.sessions = [s for s in api.sessions if s["id"] != OWNED]   # then deleted
    for _ in range(3):
        await _tick(svc)
    assert calls == [] and _gets(api, OWNED) == []
    await svc.aclose()


@pytest.mark.asyncio
async def test_two_quick_sightings_do_not_confirm_an_archive() -> None:
    """A stopping CLI's bridge is archived+connected for seconds; forced or shallow reads
    can come seconds apart. The candidate must persist for ARCHIVE_CONFIRM_S."""
    api = FakeApi()
    assert rs.ARCHIVE_CONFIRM_S >= 20.0               # well past a stopping CLI's ~4 s
    svc, calls = _sync_service(api, archive_confirm_s=30.0)
    await _tick(svc)
    _owned_raw(api).update(session_status="archived", connection_status="connected")
    for _ in range(28):
        await _tick(svc, deep=False)                  # 1 s apart, fresh first-page rows
    assert calls == []
    for _ in range(3):
        await _tick(svc, deep=False)
    assert calls == [("vp-1", "archived", OWNED)]
    await svc.aclose()


@pytest.mark.asyncio
async def test_a_replayed_tail_row_is_not_a_new_sighting() -> None:
    """Between deep walks the rows past the first pages are the last walk's copy: an
    archived+connected row seen once there must not confirm on later shallow polls."""
    api = FakeApi()
    api.list_page_size = 1
    api.sessions = ([_session(f"session_9Fill{i}") for i in range(rs.SHALLOW_LIST_PAGES)]
                    + [_session(OWNED, session_status="archived")])
    svc, calls = _sync_service(api)
    await _tick(svc)                                   # deep: one sighting
    for _ in range(int(rs.ARCHIVE_CONFIRM_S) + 5):
        await _tick(svc, deep=False)                   # shallow: tail replayed
        svc._accounts["acct"].deep_at = svc._test_clock["t"] + 10_000  # type: ignore[attr-defined]
    assert calls == []
    svc._accounts["acct"].deep_at = 0.0
    await _tick(svc, deep=False)                       # a real second sighting, later
    assert calls == [("vp-1", "archived", OWNED)]
    await svc.aclose()


@pytest.mark.asyncio
async def test_reconcile_archives_a_retired_rows_session_on_a_complete_walk_once() -> None:
    api = FakeApi()
    # OWNED's url is also on a live ViberPit record (owned_urls): never touched.
    retired = [f"https://claude.ai/code/{SID}", None, f"https://claude.ai/code/{OTHER}",
               OWNED_URL]
    next(s for s in api.sessions if s["id"] == OTHER)["session_status"] = "archived"
    svc, _ = _sync_service(api, retired=retired)
    await _tick(svc)
    assert api.archived == [SID]                     # OTHER was already archived
    assert SID not in {s["id"] for s in (await svc.list_sessions())["sessions"]}
    # Un-archived in the Claude app afterwards: that sticks.
    next(s for s in api.sessions if s["id"] == SID)["session_status"] = "idle"
    await _tick(svc)
    await _tick(svc)
    assert api.archived == [SID]
    await svc.aclose()


@pytest.mark.asyncio
async def test_reconcile_waits_for_a_complete_deep_walk(monkeypatch) -> None:
    api = FakeApi()
    retired = [f"https://claude.ai/code/{SID}"]
    svc, _ = _sync_service(api, retired=retired)
    # A deep walk cut short by the page budget is not the whole list.
    api.list_page_size = 1
    monkeypatch.setattr("server.remote_sessions.client.MAX_LIST_PAGES", 1)
    await _tick(svc)
    assert api.archived == []
    # Shallow polls in between deep walks never reconcile either.
    monkeypatch.undo()
    api.list_page_size = None
    svc._accounts["acct"].deep_at = svc._test_clock["t"] + 10_000  # type: ignore[attr-defined]
    await _tick(svc, deep=False)
    assert api.archived == []
    svc._accounts["acct"].deep_at = 0.0
    await _tick(svc, deep=False)
    assert api.archived == [SID]
    await svc.aclose()


@pytest.mark.asyncio
async def test_reconcile_retries_a_failed_archive_on_the_next_walk() -> None:
    api = FakeApi()
    api.status_for[("POST", f"/v1/sessions/{SID}/archive")] = 500
    svc, _ = _sync_service(api, retired=[f"https://claude.ai/code/{SID}"])
    await _tick(svc)
    assert api.archived == []
    del api.status_for[("POST", f"/v1/sessions/{SID}/archive")]
    await _tick(svc)
    assert api.archived == [SID]
    await svc.aclose()


@pytest.mark.asyncio
async def test_retire_deleted_deletes_the_cse_id_and_never_raises(caplog) -> None:
    api = FakeApi()
    svc, _ = _sync_service(api)
    await svc.retire_deleted("acct", OWNED_URL)
    assert api.deleted == ["cse_03ViberPit"]
    assert OWNED not in {s["id"] for s in api.sessions}
    with caplog.at_level(logging.INFO, logger="server.remote_sessions.service"):
        await svc.retire_deleted("acct", OWNED_URL)          # already gone: 404 is fine
    assert api.deleted == ["cse_03ViberPit"] * 2
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    api.status_for[("DELETE", "/v1/code/sessions/cse_01AbcDEF")] = 500
    await svc.retire_deleted("acct", f"https://claude.ai/code/{SID}")
    n = len(api.requests)
    for account, url in ((None, OWNED_URL), ("acct", None), ("acct", "https://x/../y"),
                         ("acct", "")):
        await svc.retire_deleted(account, url)  # type: ignore[arg-type]
    assert len(api.requests) == n
    await svc.aclose()


@pytest.mark.asyncio
async def test_retire_deleted_is_inert_when_off_without_login_or_on_a_bug() -> None:
    api = FakeApi()
    off = _service(api, enabled=False, archive_sync_enabled=lambda: True)
    await off.retire_deleted("acct", OWNED_URL)
    nologin = _service(api, creds=None, archive_sync_enabled=lambda: True)
    await nologin.retire_deleted("acct", OWNED_URL)

    def broken() -> bool:
        raise RuntimeError("settings")
    bug = _service(api, archive_sync_enabled=broken)
    await bug.retire_deleted("acct", OWNED_URL)
    raising = _service(api, archive_sync_enabled=lambda: True)

    def creds_boom(account: str) -> Credentials:
        raise RuntimeError("keyring")
    raising._credentials_fn = creds_boom
    await raising.retire_deleted("acct", OWNED_URL)
    assert api.requests == []
    for svc in (off, nologin, bug, raising):
        await svc.aclose()


# ---------------------------------------------------------------- edge-delegated sync
# Worker hosts (plan addendum): the edge pushes the fleet's live owned sessions
# (``sync_owned``) and archives the confirmed decisions on the owning host.

EDGE_OWNED = [["vp-1", "acct", OWNED_URL]]


async def _edge_tick(svc: rs.RemoteSessionsService, owned: Any = None,
                     failed: Any = ()) -> dict:
    """The edge's round: the clock moves on, the edge pushes its snapshot (collecting
    what the last refreshes queued), then the poller refreshes."""
    clock = svc._test_clock  # type: ignore[attr-defined]
    clock["t"] += rs.DEEP_LIST_S
    got = svc.sync_owned(EDGE_OWNED if owned is None else owned, list(failed))
    state = svc._accounts.get("acct")
    if state is not None:
        state.next_at = 0.0
    await svc.refresh()
    return got


def _decision(vp_id: str = "vp-1", how: str = "archived", key: str = OWNED) -> dict:
    return {"vpId": vp_id, "how": how, "key": key}


@pytest.mark.asyncio
async def test_a_fresh_edge_snapshot_queues_the_archive_for_the_edge() -> None:
    """A worker's session has no local driver: the edge's snapshot is the live source,
    and the confirmed decision goes back to the edge, never archived on the primary. It
    is handed once per lease and stands until the snapshot stops showing the session
    (the edge archived it)."""
    api = FakeApi()
    svc, calls = _sync_service(api, live=[])           # no local driver for vp-1
    assert (await _edge_tick(svc))["archive"] == []
    _owned_raw(api).update(session_status="archived", connection_status="connected")
    await _edge_tick(svc)                              # first sighting
    await _edge_tick(svc)                              # confirmed: queued
    assert calls == []
    clock = svc._test_clock  # type: ignore[attr-defined]
    assert svc.sync_owned(EDGE_OWNED, [])["archive"] == [_decision()]
    clock["t"] += rs.EDGE_HANDOFF_LEASE_S / 2
    assert svc.sync_owned(EDGE_OWNED, [])["archive"] == []      # within the lease
    clock["t"] += rs.EDGE_HANDOFF_LEASE_S
    # The edge died mid-round (no archive, no failure report): handed again.
    assert svc.sync_owned(EDGE_OWNED, [])["archive"] == [_decision()]
    clock["t"] += rs.EDGE_HANDOFF_LEASE_S
    assert svc.sync_owned([], [])["archive"] == []              # archived: gone
    clock["t"] += rs.EDGE_HANDOFF_LEASE_S
    assert svc.sync_owned(EDGE_OWNED, [])["archive"] == []      # resolved for good
    assert calls == []
    await svc.aclose()


@pytest.mark.asyncio
async def test_a_queued_decision_is_dropped_when_the_session_moved_to_a_new_url() -> None:
    """Resumed on a new CLI (new url) or un-archived before the edge ran it: a stale
    decision must not archive the session late."""
    api = FakeApi()
    svc, calls = _sync_service(api, live=[])
    _owned_raw(api).update(session_status="archived", connection_status="connected")
    await _edge_tick(svc)
    await _edge_tick(svc)                              # confirmed: queued
    moved = [["vp-1", "acct", f"https://claude.ai/code/{SID}"]]
    assert svc.sync_owned(moved, [])["archive"] == []
    assert svc._pending == {} and calls == []
    await svc.aclose()


@pytest.mark.asyncio
async def test_a_deleted_session_on_a_worker_is_queued_as_deleted() -> None:
    api = FakeApi()
    svc, calls = _sync_service(api, live=[])
    await _edge_tick(svc)                              # seen connected
    api.sessions = [s for s in api.sessions if s["id"] != OWNED]
    await _edge_tick(svc)
    await _edge_tick(svc)
    assert (await _edge_tick(svc))["archive"] == [_decision(how="deleted")]
    assert calls == []
    await svc.aclose()


@pytest.mark.asyncio
async def test_a_failed_edge_archive_is_re_decided() -> None:
    api = FakeApi()
    svc, calls = _sync_service(api, live=[])
    _owned_raw(api).update(session_status="archived", connection_status="connected")
    await _edge_tick(svc)
    await _edge_tick(svc)
    assert svc.sync_owned(EDGE_OWNED, [])["archive"] == [_decision()]
    # A key never handed out is not a failure report: it changes nothing.
    assert svc.sync_owned(EDGE_OWNED, ["session_9Bogus", 7, None])["archive"] == []
    assert OWNED in svc._pending
    # The edge could not archive it: released, re-decided by the next refresh (the
    # evidence still stands) and handed again at once — no lease wait.
    assert (await _edge_tick(svc, failed=[OWNED]))["archive"] == []
    assert svc.sync_owned(EDGE_OWNED, [])["archive"] == [_decision()]
    await _edge_tick(svc)
    assert (await _edge_tick(svc))["archive"] == [_decision()]
    assert calls == []
    await svc.aclose()


@pytest.mark.asyncio
async def test_a_stale_edge_snapshot_falls_back_to_the_local_drivers() -> None:
    api = FakeApi()
    svc, calls = _sync_service(api)                    # the local provider has vp-1
    _owned_raw(api).update(session_status="archived", connection_status="connected")
    for _ in range(3):
        await _edge_tick(svc, owned=[])                # a fresh snapshot without vp-1
    assert calls == [] and svc.sync_owned([], [])["archive"] == []
    for _ in range(3):
        await _tick(svc)                               # no push: stale after the TTL
    assert rs.EDGE_OWNED_TTL_S < rs.DEEP_LIST_S
    assert calls == [("vp-1", "archived", OWNED)]
    await svc.aclose()


@pytest.mark.asyncio
async def test_an_uncollected_decision_expires_and_is_re_decided_locally() -> None:
    api = FakeApi()
    svc, calls = _sync_service(api)
    await _edge_tick(svc)
    _owned_raw(api).update(session_status="archived", connection_status="connected")
    await _edge_tick(svc)
    await _edge_tick(svc)                              # confirmed: queued for the edge
    assert calls == [] and list(svc._pending) == [OWNED]
    # The edge never comes back for it.
    for _ in range(int(rs.EDGE_PENDING_TTL_S // rs.DEEP_LIST_S) + 3):
        await _tick(svc)
    assert calls == [("vp-1", "archived", OWNED)]
    assert svc.sync_owned(EDGE_OWNED, [])["archive"] == []   # not handed out as well
    await svc.aclose()


@pytest.mark.asyncio
async def test_reconcile_never_archives_a_key_the_edge_snapshot_holds_live() -> None:
    api = FakeApi()
    sid_url = f"https://claude.ai/code/{SID}"
    svc, _ = _sync_service(api, live=[], retired=[sid_url])
    await _edge_tick(svc, owned=[["vp-9", "acct", sid_url]])
    assert api.archived == []
    await _tick(svc)                                   # snapshot stale: not live any more
    assert api.archived == [SID]
    await svc.aclose()


@pytest.mark.asyncio
async def test_sync_owned_off_returns_nothing_and_drops_the_snapshot() -> None:
    api = FakeApi()
    svc, calls = _sync_service(api, live=[])
    _owned_raw(api).update(session_status="archived", connection_status="connected")
    await _edge_tick(svc)
    await _edge_tick(svc)                              # queued
    assert list(svc._pending) == [OWNED]
    svc._test_sync["sync"] = False  # type: ignore[attr-defined]
    assert svc.sync_owned(EDGE_OWNED, []) == {"archive": []}
    assert svc._edge_owned is None and svc._pending == {}
    svc._test_sync["sync"] = True  # type: ignore[attr-defined]
    off = _service(api, enabled=False, archive_sync_enabled=lambda: True)
    assert off.sync_owned(EDGE_OWNED, []) == {"archive": []}
    assert off._edge_owned is None
    assert calls == []
    for s in (svc, off):
        await s.aclose()


def test_sync_owned_validates_what_crosses_the_rpc() -> None:
    svc = _service(FakeApi(), archive_sync_enabled=lambda: True)
    junk: list = ["junk", None, [1, 2, 3], ["a", "b"], ["vp-2", "acct", 5],
                  ("vp-3", "acct", OWNED_URL), {"vpId": "x"}]
    svc.sync_owned([["vp-1", "acct", OWNED_URL], ["vp-4", None, None]] + junk, "nope")
    assert svc._edge_owned == [("vp-1", "acct", OWNED_URL), ("vp-4", None, None),
                               ("vp-3", "acct", OWNED_URL)]
    svc.sync_owned("not a list", None)
    assert svc._edge_owned == []
    many = [[f"vp-{i}", "acct", OWNED_URL] for i in range(rs.MAX_EDGE_OWNED + 10)]
    svc.sync_owned(many, [OWNED] * (rs.MAX_EDGE_OWNED + 10))
    assert svc._edge_owned is not None and len(svc._edge_owned) == rs.MAX_EDGE_OWNED


def test_codes_and_statuses_agree() -> None:
    assert set(rs.HTTP_STATUS) == set(rs.CODES)
    with pytest.raises(ValueError):
        rs.RemoteSessionsError("NOPE")


# ================================================================= view

@pytest.mark.asyncio
async def test_view_drops_snapshot_overlap_and_resets_on_a_new_epoch() -> None:
    q: asyncio.Queue = asyncio.Queue()

    async def live():
        while True:
            yield await q.get()

    released: list[bool] = []

    async def touch() -> dict:
        return {"epoch": 1}

    view = RemoteSessionView({"epoch": 1, "head": 1, "events": [
        {"type": "user", "_remote": {"epoch": 1, "seq": 0}}]}, live(),
        lambda: released.append(True), touch)
    assert view.snapshot == [{"type": "user"}]
    for item in ({"type": "a", "_remote": {"epoch": 1, "seq": 1}},
                 {"type": "b", "_remote": {"epoch": 1, "seq": 2}},
                 {"type": "c", "_remote": {"epoch": 2, "seq": 0}}):
        q.put_nowait(item)
    got = [e.to_wire() async for e in view.events()]
    assert [w["type"] for w in got] == ["b", "error"]
    assert got[-1]["code"] == RESET_CODE
    assert released == [True]


@pytest.mark.asyncio
async def test_view_resets_when_its_watcher_is_gone() -> None:
    async def live():
        await asyncio.sleep(3600)
        yield {}

    async def touch() -> dict:
        raise rs.RemoteSessionsError(rs.NOT_WATCHED)

    view = RemoteSessionView({"epoch": 1, "head": -1, "events": []}, live(), lambda: None,
                             touch)
    with patch("server.remote_sessions.view.TOUCH_S", 0.01):
        got = [e.to_wire() async for e in view.events()]
    assert [w["code"] for w in got] == [RESET_CODE]


# ================================================================= daemon RPC round trip

@pytest.mark.asyncio
async def test_daemon_rpc_round_trip_streams_over_the_event_bus() -> None:
    from server.ipc.client import DaemonClient
    from server.ipc.daemon import create_daemon_app
    from server.ipc.remote_sessions_rpc import register_remote_sessions
    from server.sessions.remote import RemoteOrchestrator
    from server.tests.ipc_harness import serve_daemon_uds

    api = FakeApi()

    class Orch:
        pass

    orch = Orch()
    orch._remote_sessions = _service(api)  # type: ignore[attr-defined]
    app = create_daemon_app()
    register_remote_sessions(app, orch)
    async with serve_daemon_uds(app) as sock:
        client = DaemonClient(sock)
        try:
            ro = RemoteOrchestrator(client)
            listed = await ro.remote_sessions_list()
            assert {s["id"] for s in listed["sessions"]} == {SID, OTHER}
            with patch("server.remote_sessions.machines.local_payload",
                       return_value={"host": "rocky", "machineIds": {"m-123": "home"}}):
                assert await ro.remote_machine_hosts() == {"m-123": "rocky"}
            view = await ro.remote_session_open(SID)
            assert "textDelta" in _types(view.snapshot)
            got: list[dict] = []

            async def consume() -> None:
                async for e in view.events():
                    got.append(e.to_wire())

            task = asyncio.create_task(consume())
            api.events[SID].append(ev_text("over the bus", mid="msg_bus"))
            await _until(lambda: any(w.get("text") == "over the bus" for w in got),
                         timeout=5.0)
            assert all("_remote" not in w for w in got)
            assert await ro.remote_session_prompt(SID, "hi") == {"ok": True, "account": "acct"}
            assert await ro.remote_session_archive(OTHER) == {"ok": True, "account": "acct"}
            assert api.archived == [OTHER]
            with pytest.raises(rs.RemoteSessionsError) as info:
                await ro.remote_session_delete(OWNED)
            assert info.value.code == rs.NOT_FOUND
            with pytest.raises(rs.RemoteSessionsError) as info:
                await ro.remote_session_answer(SID, "nope", decision="allow")
            assert info.value.code == rs.ASK_NOT_PENDING
            with pytest.raises(rs.RemoteSessionsError) as info:
                await ro.remote_session_open("session_99Nope")
            assert info.value.code == rs.NOT_FOUND
            assert await ro.remote_session_delete(SID) == {"ok": True, "account": "acct"}
            assert (await ro.remote_sessions_list())["sessions"] == []
            # The edge's archive-sync round and its permanent-delete relay (worker hosts).
            orch._remote_sessions._archive_sync_fn = lambda: True  # type: ignore[attr-defined]
            assert await ro.remote_sessions_sync(owned=EDGE_OWNED, failed=[]) == {
                "archive": []}
            assert orch._remote_sessions._edge_owned == [  # type: ignore[attr-defined]
                ("vp-1", "acct", OWNED_URL)]
            assert await ro.remote_session_retire(account="acct", url=OWNED_URL) == {
                "ok": True}
            assert api.deleted[-1] == "cse_03ViberPit"
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        finally:
            await client.aclose()
            await orch._remote_sessions.aclose()  # type: ignore[attr-defined]


# ================================================================= HTTP + /ws (in process)

_H = {"Tailscale-User-Login": "testuser@example.com"}
_ENV = {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:", "VIBERPIT_DEV": "1",
        "VIBERPIT_TAILNET_ALLOWLIST": ""}


def _app(api: FakeApi):
    from server.app import create_app
    from server.sessions.orchestrator import SessionOrchestrator
    with patch.dict(os.environ, _ENV):
        orch = SessionOrchestrator(poll_interval=9999.0, usage_fn=lambda name: None)
        app = create_app(orchestrator=orch)
    orch._remote_sessions = _service(api)  # type: ignore[attr-defined]
    return app


def _person():
    """Pass the person-only gate (an attested remote browser) for the request."""
    return patch("server.api.remote_sessions.human_gate_via", return_value=None)


def test_http_routes_list_prompt_answer_and_audit() -> None:
    api = FakeApi()
    api.events[SID] += [ev_can_use_tool("r1", "tu1")]
    with patch.dict(os.environ, _ENV), TestClient(_app(api)) as c, \
            patch("server.api.remote_sessions.record_audit") as audit, _person():
        r = c.get("/api/remote-sessions", headers=_H)
        assert r.status_code == 200 and {s["id"] for s in r.json()["sessions"]} == {SID, OTHER}
        r = c.post(f"/api/remote-sessions/{SID}/prompt", json={"text": "go"}, headers=_H)
        assert r.status_code == 200 and r.json() == {"ok": True, "account": "acct"}
        assert audit.call_args.kwargs["type"] == "remote_session.prompt"
        assert audit.call_args.kwargs["detail"]["outcome"] == "sent"
        assert "go" not in json.dumps(audit.call_args.kwargs["detail"])
        # Not viewed yet (even if background-synced) -> 409; after the /ws open it is
        # answerable.
        r = c.post(f"/api/remote-sessions/{SID}/answer",
                   json={"askId": "r1", "decision": "allow"}, headers=_H)
        assert r.status_code == 409 and r.json()["detail"]["code"] == rs.NOT_WATCHED
        assert audit.call_args.kwargs["detail"]["outcome"] == rs.NOT_WATCHED
        with c.websocket_connect("/ws", headers=_H) as ws:
            ws.send_text(json.dumps({"type": "attach", "sessionId": f"remote:{SID}"}))
            frames = _drain_until(ws, "replayComplete")
            types = _types(frames)
            assert types[0] == "replayReset" and "permissionRequest" in types
            assert all(f.get("sessionId") == f"remote:{SID}" for f in frames)
            r = c.post(f"/api/remote-sessions/{SID}/answer",
                       json={"askId": "r1", "decision": "allow"}, headers=_H)
            assert r.status_code == 200 and r.json()["sent"] is True
            assert audit.call_args.kwargs["type"] == "remote_session.answer"
            ws.send_text(json.dumps({"type": "prompt", "sessionId": f"remote:{SID}",
                                     "text": "no"}))
            err = _drain_until(ws, "error")
            assert any(f.get("code") == "REMOTE_SESSION_FRAME_UNSUPPORTED" for f in err)
            ws.send_text(json.dumps({"type": "detach", "sessionId": f"remote:{SID}"}))
        r = c.post(f"/api/remote-sessions/{SID}/answer", json={"askId": "r1",
                                                               "decision": "maybe"}, headers=_H)
        assert r.status_code == 422


def test_http_archive_and_delete_audit_and_drop_the_session_from_the_list() -> None:
    api = FakeApi()
    with patch.dict(os.environ, _ENV), TestClient(_app(api)) as c, \
            patch("server.api.remote_sessions.record_audit") as audit, _person():
        assert {s["id"] for s in c.get("/api/remote-sessions", headers=_H).json()[
            "sessions"]} == {SID, OTHER}
        r = c.post(f"/api/remote-sessions/{SID}/archive", headers=_H)
        assert r.status_code == 200 and r.json() == {"ok": True, "account": "acct"}
        assert audit.call_args.kwargs["type"] == "remote_session.archive"
        assert audit.call_args.kwargs["detail"] == {"session_id": SID, "account": "acct",
                                                    "outcome": "archived"}
        r = c.delete(f"/api/remote-sessions/{OTHER}", headers=_H)
        assert r.status_code == 200 and r.json() == {"ok": True, "account": "acct"}
        assert audit.call_args.kwargs["type"] == "remote_session.delete"
        assert audit.call_args.kwargs["detail"] == {"session_id": OTHER, "account": "acct",
                                                    "outcome": "deleted"}
        assert c.get("/api/remote-sessions", headers=_H).json()["sessions"] == []
        # A ViberPit-run session is archived through ViberPit, never here.
        r = c.delete(f"/api/remote-sessions/{OWNED}", headers=_H)
        assert r.status_code == 404 and r.json()["detail"]["code"] == rs.NOT_FOUND
        assert audit.call_args.kwargs["type"] == "remote_session.delete"
        assert audit.call_args.kwargs["detail"] == {"session_id": OWNED,
                                                    "outcome": rs.NOT_FOUND}
    assert api.archived == [SID] and api.deleted == ["cse_" + OTHER.removeprefix("session_")]


def test_http_list_names_machines_by_host_then_operator_label() -> None:
    """``machineName``: the ViberPit host whose config carries the id, else the operator's
    Settings label (round-tripped through ``PUT /api/settings``), else null."""
    api = FakeApi()
    app = _app(api)
    on_dobby = {"host": "dobby", "machineIds": {"m-123": "home"}}
    with patch.dict(os.environ, _ENV), TestClient(app) as c, \
            patch("server.remote_sessions.machines.local_payload",
                  return_value={"host": "dobby", "machineIds": {}}) as local:
        rows = c.get("/api/remote-sessions", headers=_H).json()["sessions"]
        assert rows and all(s["machineId"] == "m-123" and s["machineName"] is None
                            for s in rows)

        r = c.put("/api/settings", json={"remoteMachineLabels": {"m-123": " Work  laptop "}},
                  headers=_H)
        assert r.status_code == 200 and r.json()["remoteMachineLabels"] == {
            "m-123": "Work laptop"}
        assert c.get("/api/settings", headers=_H).json()["remoteMachineLabels"] == {
            "m-123": "Work laptop"}
        rows = c.get("/api/remote-sessions", headers=_H).json()["sessions"]
        assert {s["machineName"] for s in rows} == {"Work laptop"}

        # A ViberPit host that carries the id outranks the label (once the cache expires).
        local.return_value = on_dobby
        app.state.remote_machine_hosts_cache = None
        rows = c.get("/api/remote-sessions", headers=_H).json()["sessions"]
        assert {s["machineName"] for s in rows} == {"dobby"}
        calls = local.call_count
        c.get("/api/remote-sessions", headers=_H)
        assert local.call_count == calls  # cached

        r = c.put("/api/settings", json={"remoteMachineLabels": {"../bad": "x"}}, headers=_H)
        assert r.status_code == 422
        r = c.put("/api/settings", json={"remoteMachineLabels": {"m-123": None}}, headers=_H)
        assert r.status_code == 200 and r.json()["remoteMachineLabels"] == {}


def test_http_send_routes_are_person_only() -> None:
    api = FakeApi()
    with patch.dict(os.environ, _ENV), TestClient(_app(api)) as c, \
            patch("server.api.remote_sessions.human_gate_via", return_value="assistant"):
        r = c.post(f"/api/remote-sessions/{SID}/prompt", json={"text": "go"}, headers=_H)
        assert r.status_code == 403 and r.json()["detail"]["code"] == "SESSION_CONTROL_HUMAN_ONLY"
        r = c.post(f"/api/remote-sessions/{SID}/answer",
                   json={"askId": "r1", "decision": "allow"}, headers=_H)
        assert r.status_code == 403
        r = c.post(f"/api/remote-sessions/{SID}/archive", headers=_H)
        assert r.status_code == 403 and r.json()["detail"]["code"] == "SESSION_CONTROL_HUMAN_ONLY"
        r = c.delete(f"/api/remote-sessions/{SID}", headers=_H)
        assert r.status_code == 403 and r.json()["detail"]["code"] == "SESSION_CONTROL_HUMAN_ONLY"
    assert api.posted == [] and api.archived == [] and api.deleted == []


def test_http_requires_identity_and_maps_disabled() -> None:
    api = FakeApi()
    app = _app(api)
    with patch.dict(os.environ, _ENV), TestClient(app) as c, _person():
        assert c.get("/api/remote-sessions").status_code == 401
        app.state.orchestrator._remote_sessions._test_flag["on"] = False
        r = c.get("/api/remote-sessions", headers=_H)
        assert r.status_code == 200 and r.json()["enabled"] is False
        r = c.post(f"/api/remote-sessions/{SID}/prompt", json={"text": "go"}, headers=_H)
        assert r.status_code == 409 and r.json()["detail"]["code"] == rs.DISABLED
        r = c.post(f"/api/remote-sessions/{SID}/archive", headers=_H)
        assert r.status_code == 409 and r.json()["detail"]["code"] == rs.DISABLED
        r = c.delete(f"/api/remote-sessions/{SID}", headers=_H)
        assert r.status_code == 409 and r.json()["detail"]["code"] == rs.DISABLED
        with c.websocket_connect("/ws", headers=_H) as ws:
            ws.send_text(json.dumps({"type": "attach", "sessionId": f"remote:{SID}"}))
            frames = _drain_until(ws, "replayComplete")
            assert any(f.get("code") == rs.DISABLED for f in frames)


def _drain_until(ws, until_type: str, timeout: float = 8.0) -> list[dict]:
    events: list[dict] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        msg = json.loads(ws.receive_text())
        events.extend(msg.get("events", []) if msg.get("type") == "batch" else [msg])
        if any(e.get("type") == until_type for e in events):
            break
    return events
