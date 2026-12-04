"""The Assistant drawer's open page is CONTEXT, never a scope (owner decision
2026-12-04, replacing D-12's read-only side chat).

The `<viberpit-context route=… session=…/>` header tells the model where the operator
is — "this session" means the one on screen — but no tool is refused because of it.
The assistant has the operator's privileges on every page; writes stay gated by the
per-mutation permission card, the operator-tier setting and the endpoints' own rules.
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from server.assistant.client import AssistantApi
from server.assistant.policy import route_allowed
from server.assistant.prompt import ASSISTANT_SYSTEM_PROMPT
from server.assistant.tools import (SESSION_TARGET_KEYS, TOOL_SPECS, ToolArgError, ToolClass,
                                    build_tools, session_id_arg)
from server.sessions import events as ev

X = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
Y = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


class _Recorder:
    """A fake loopback API that records every request it is sent."""

    def __init__(self, body: object = None) -> None:
        self.seen: list[tuple[str, str, dict]] = []
        self._body = {"ok": True} if body is None else body

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.seen.append((req.method, req.url.path, dict(req.url.params)))
        return httpx.Response(200, json=self._body)

    def api(self) -> AssistantApi:
        return AssistantApi(base_url="http://127.0.0.1:1", token="ccas1:x",
                            session_id="asst-1", transport=httpx.MockTransport(self.handler))


def _tool(tools, name):
    return next(t for t in tools if t.name == name)


def _text(out: dict) -> str:
    return out["content"][0]["text"]


# --------------------------------------------------------------------------- #
# The tool layer has no notion of the open page
# --------------------------------------------------------------------------- #

def test_build_tools_takes_no_scope():
    import inspect
    assert "current_scope" not in inspect.signature(build_tools).parameters


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args,route", [
    ("send_prompt", {"id": X, "text": "go"}, f"/api/sessions/{X}/prompt"),
    ("archive_sessions", {"ids": [X, Y], "titles": ["a", "b"]},
     "/api/sessions/batch/archive"),
    ("trigger_automation_action", {"id": "pr-doctor", "kind": "fix", "item_id": "o/r#1"},
     None),
    ("consolidate_prs", {"repo": "o/r", "numbers": [1, 2]}, None),
])
async def test_writes_reach_their_endpoint(name, args, route):
    rec = _Recorder()
    out = await _tool(build_tools(rec.api()), name).handler(args)
    assert out.get("is_error") is not True, _text(out)
    assert len(rec.seen) == 1
    if route is not None:
        assert rec.seen[0][:2] == ("POST", route)


# --------------------------------------------------------------------------- #
# Session ids are validated and canonicalised before any HTTP call
# --------------------------------------------------------------------------- #

_CRAFTED = [f"{Y}/../{X}", f"{X}?", f"{X}#", f"{X}/prompt?x=", f"{X}%2F..", f"{X}/",
            f"{X}\x00", f"{X[:-1]}"]


@pytest.mark.parametrize("raw", _CRAFTED + ["", "abc", 7, None])
def test_session_id_arg_rejects_anything_but_a_bare_session_id(raw):
    with pytest.raises(ToolArgError):
        session_id_arg(raw)


def test_session_id_arg_canonicalises_case_and_padding():
    assert session_id_arg(f"  {X.upper()} ") == X


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", _CRAFTED)
async def test_a_crafted_id_is_an_argument_error(raw):
    rec = _Recorder()
    tools = build_tools(rec.api())
    out = await _tool(tools, "archive_session").handler({"id": raw})
    assert out["is_error"] is True and "session id" in _text(out)
    out = await _tool(tools, "archive_sessions").handler(
        {"ids": [Y, raw], "titles": ["other", "crafted"]})
    assert out["is_error"] is True and "session id" in _text(out)
    assert rec.seen == []


@pytest.mark.asyncio
async def test_the_canonical_id_is_the_id_that_is_sent():
    rec = _Recorder()
    tools = build_tools(rec.api())
    await _tool(tools, "send_prompt").handler({"id": f" {Y.upper()} ", "text": "go"})
    await _tool(tools, "archive_sessions").handler(
        {"ids": [Y.upper()], "titles": ["a"]})
    assert [(m, p) for m, p, _ in rec.seen] == [
        ("POST", f"/api/sessions/{Y}/prompt"), ("POST", "/api/sessions/batch/archive")]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args", [
    # Path arguments OTHER than the session id: a dot-segment in any of them would
    # normalise onto a session route, so the client refuses the path outright.
    ("delete_watch", {"id": f"../../sessions/{X}"}),
    ("delete_notification_rule", {"id": f"../../sessions/{X}"}),
    ("answer_question", {"id": Y, "question_id": f"../../{X}/prompt", "selected": ["a"]}),
    ("resolve_permission", {"id": Y, "perm_id": f"../../{X}/prompt", "decision": "allow"}),
    ("set_automation_enabled", {"id": f"../sessions/{X}", "enabled": False}),
])
async def test_no_path_argument_can_climb_onto_another_route(name, args):
    rec = _Recorder()
    out = await _tool(build_tools(rec.api()), name).handler(args)
    assert out["is_error"] is True
    assert rec.seen == []


def test_targeted_keys_are_real_schema_properties():
    """A key that is not in the tool's input schema would never be canonicalised."""
    tools = {t.name: t for t in build_tools(_Recorder().api(), operator=True)}
    for name, keys in SESSION_TARGET_KEYS.items():
        schema = tools[name].input_schema
        # Either an explicit JSON schema or the SDK's `{"name": type}` shorthand.
        props = schema.get("properties", schema)
        assert keys and set(keys) <= set(props), (name, keys, sorted(props))


# --------------------------------------------------------------------------- #
# The two new READ tools
# --------------------------------------------------------------------------- #

def test_the_diff_description_does_not_overclaim_redaction():
    tools = {t.name: t for t in build_tools(_Recorder().api())}
    desc = tools["get_session_diff"].description
    assert "Credential-shaped strings" in desc and "#3242" in desc
    assert "Secrets in the patch are redacted" not in desc


def test_the_new_tools_are_read_class():
    assert TOOL_SPECS["get_session_diff"].tool_class is ToolClass.READ
    assert TOOL_SPECS["search_session_transcript"].tool_class is ToolClass.READ


@pytest.mark.asyncio
async def test_get_session_diff_reads_the_summary_and_passes_it_through():
    body = {"base": "abc", "head": "def", "additions": 7, "deletions": 2, "truncated": False,
            "files": [{"path": "a.py", "oldPath": None, "status": "modified", "additions": 7,
                       "deletions": 2, "binary": False, "tooLarge": False, "hunks": []}]}
    rec = _Recorder(body)
    out = await _tool(build_tools(rec.api()), "get_session_diff").handler({"session_id": X})
    assert rec.seen == [("GET", f"/api/sessions/{X}/diff", {"summary": "1"})]
    assert route_allowed("GET", f"/api/sessions/{X}/diff")
    data = json.loads(_text(out))["data"]
    assert data["additions"] == 7 and data["deletions"] == 2 and data["base"] == "abc"
    assert data["files"] == [{"path": "a.py", "oldPath": None, "status": "modified",
                              "additions": 7, "deletions": 2, "binary": False,
                              "tooLarge": False}]


@pytest.mark.asyncio
async def test_get_session_diff_caps_the_file_list_and_reports_the_cut():
    files = [{"path": f"f{i}.py", "status": "added", "additions": 1, "deletions": 0,
              "hunks": []} for i in range(250)]
    rec = _Recorder({"files": files, "additions": 250, "deletions": 0, "truncated": False})
    out = await _tool(build_tools(rec.api()), "get_session_diff").handler({"session_id": X})
    env = json.loads(_text(out))
    assert len(env["data"]["files"]) < 250
    assert env["truncated"] == 250 - len(env["data"]["files"])


@pytest.mark.asyncio
async def test_get_session_diff_full_asks_the_endpoint_for_bounded_patch_text():
    """summary=false is the endpoint's `format=patch` view: it renders, budgets and
    redacts; the tool only chunks each patch for the envelope's per-string cap."""
    patch = "".join(f"+line {i}\n" for i in range(400))
    body = {"files": [{"path": "a.py", "status": "modified", "additions": 400,
                       "deletions": 0, "patch": patch}],
            "additions": 400, "deletions": 0, "truncated": False,
            "cut": {"filesOmitted": 0, "patchesTruncated": 0, "patchesOmitted": 0,
                    "patchBytesOmitted": 0, "maxFiles": 10, "maxPatchBytes": 24000}}
    rec = _Recorder(body)
    out = await _tool(build_tools(rec.api()), "get_session_diff").handler(
        {"session_id": X, "summary": False})
    assert rec.seen == [("GET", f"/api/sessions/{X}/diff",
                         {"format": "patch", "max_files": "10", "max_patch_bytes": "24000"})]
    data = json.loads(_text(out))["data"]
    assert "".join(data["files"][0]["patch"]) == patch
    assert data["cut"] == body["cut"]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit,sent", [(None, "20"), (5, "5"), (500, "50"), (-3, "1")])
async def test_search_session_transcript_calls_the_in_session_search(limit, sent):
    body = {"hits": [{"turnId": "t1", "ordinal": 0, "role": "user", "snippet": "refund total",
                      "matchStart": 0, "matchEnd": 6}], "truncated": False, "totalTurns": 9}
    rec = _Recorder(body)
    args: dict = {"session_id": X, "q": "refund"}
    if limit is not None:
        args["limit"] = limit
    out = await _tool(build_tools(rec.api()), "search_session_transcript").handler(args)
    assert rec.seen == [("GET", f"/api/sessions/{X}/search", {"q": "refund", "limit": sent})]
    assert route_allowed("GET", f"/api/sessions/{X}/search")
    assert json.loads(_text(out))["data"] == body


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["ten", 2.5, True, [3]])
async def test_search_session_transcript_rejects_a_non_integer_limit(limit):
    rec = _Recorder()
    out = await _tool(build_tools(rec.api()), "search_session_transcript").handler(
        {"session_id": X, "q": "refund", "limit": limit})
    assert out["is_error"] is True and "limit" in _text(out) and rec.seen == []


@pytest.mark.asyncio
async def test_search_session_transcript_rejects_an_empty_query_locally():
    rec = _Recorder()
    out = await _tool(build_tools(rec.api()), "search_session_transcript").handler(
        {"session_id": X, "q": "   "})
    assert out["is_error"] is True and rec.seen == []


def test_the_list_search_route_is_not_mistaken_for_a_session_search():
    assert not route_allowed("GET", "/api/sessions/search/search")
    assert not route_allowed("POST", f"/api/sessions/{X}/diff")
    assert not route_allowed("POST", f"/api/sessions/{X}/search")

# --------------------------------------------------------------------------- #
# Prompt
# --------------------------------------------------------------------------- #

def test_the_prompt_treats_the_open_page_as_context_not_a_limit():
    assert "side chat" not in ASSISTANT_SYSTEM_PROMPT
    assert "never act on it" not in ASSISTANT_SYSTEM_PROMPT
    assert ("The context header names the page the operator has open. It is context, "
            "never a limit") in ASSISTANT_SYSTEM_PROMPT
    assert "{" not in ASSISTANT_SYSTEM_PROMPT


# --------------------------------------------------------------------------- #
# Claude driver: a write to the viewed session still goes through its card
# --------------------------------------------------------------------------- #

def _assistant_driver(sid: str, reg):
    from server.sessions.claude_driver import ClaudeAgentDriver
    from server.tests.fakes.fake_sdk import FakeSDKClient

    def factory(cwd, config_dir, can_use_tool, mode, resume, *, on_pre_compact=None, **_):
        return FakeSDKClient([], on_can_use_tool=can_use_tool)

    return ClaudeAgentDriver(sid, "primary", "/tmp/r", "/tmp/cfg", mode="interactive",
                             sdk_factory=factory, registry=reg, identity="me",
                             assistant_api=_Recorder().api())


async def _card_for(d, out_q: asyncio.Queue, tool: str, args: dict):
    task = asyncio.create_task(d._can_use_tool(f"mcp__viberpit__{tool}", args))
    for _ in range(200):
        while not out_q.empty():
            e = out_q.get_nowait()
            if isinstance(e, ev.PermissionRequest):
                return task, e
        await asyncio.sleep(0.005)
    task.cancel()
    raise AssertionError(f"{tool}: no permission card was raised")


@pytest.mark.parametrize("decision", ["allow", "deny"])
def test_a_write_to_the_viewed_session_raises_its_card_and_honours_it(decision):
    from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

    from server.sessions.permissions import PermissionRegistry

    async def run():
        reg = PermissionRegistry()
        d = _assistant_driver(f"asst-ctx-{decision}", reg)
        await d.start()
        try:
            # The drawer is open on session X.
            await d.send_prompt("archive this one",
                                context={"route": f"/sessions/{X}", "sessionId": X})
            await asyncio.sleep(0.05)
            out_q: asyncio.Queue = asyncio.Queue()
            d._subscribers.add(out_q)
            for tool, args in [
                ("send_prompt", {"id": X, "text": "go"}),
                ("archive_sessions", {"ids": [X], "titles": ["Viewed"]}),
                ("trigger_automation_action",
                 {"id": "pr-doctor", "kind": "fix", "item_id": "o/r#1"}),
            ]:
                task, card = await _card_for(d, out_q, tool, args)
                assert card.tool.endswith(tool)
                assert d.resolve_permission(card.perm_id, decision, "me") is True
                result = await asyncio.wait_for(task, 2)
                want = PermissionResultAllow if decision == "allow" else PermissionResultDeny
                assert isinstance(result, want), (tool, result)
        finally:
            await d.aclose()

    asyncio.run(run())


def test_a_read_of_the_viewed_session_stays_card_free():
    from claude_agent_sdk import PermissionResultAllow

    from server.sessions.permissions import PermissionRegistry

    async def run():
        reg = PermissionRegistry()
        d = _assistant_driver("asst-ctx-read", reg)
        await d.start()
        try:
            await d.send_prompt("what changed?",
                                context={"route": f"/sessions/{X}", "sessionId": X})
            await asyncio.sleep(0.05)
            ok = await asyncio.wait_for(
                d._can_use_tool("mcp__viberpit__get_session", {"id": X}), 2)
            assert isinstance(ok, PermissionResultAllow)
            assert reg.pending("asst-ctx-read") == []
        finally:
            await d.aclose()

    asyncio.run(run())
