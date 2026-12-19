"""`use_browser`: the session tool that picks a Claude in Chrome browser (Task 5).

Mount predicate, handler (ONE call to the bound orchestrator seam), the system-prompt
index, and the orchestrator wiring of ``browser_tools`` from ``browser_eligible``."""
from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import pytest

from server.mcp_spec import ToolClass
from server.sessions.tools.context import SessionToolContext
from server.sessions.tools.registry import SESSION_TOOL_SPECS, TURN_SIGNAL_NAMES, mounted_names
from server.sessions.tools.tools import build_session_tools


def _ctx(*, use_browser=None, confirm=None, browser_tools=True, signalling_tools=True):
    return SessionToolContext(session_id="s1", identity="u@x", kind="coding",
                              engine="claude_code", record=lambda: None,
                              signalling_tools=signalling_tools, browser_tools=browser_tools,
                              use_browser=use_browser, confirm_browser_switch=confirm)


def _tool(ctx, name="use_browser"):
    return next(t for t in build_session_tools(ctx) if t.name == name)


def test_spec_is_a_signal_and_not_a_turn_signal():
    spec = SESSION_TOOL_SPECS["use_browser"]
    assert spec.tool_class is ToolClass.SIGNAL
    assert spec.title == "Choose a browser for Claude in Chrome"
    assert "use_browser" not in TURN_SIGNAL_NAMES


@pytest.mark.parametrize("signalling,browser,mounted", [
    (True, True, True), (True, False, False), (False, True, False), (False, False, False)])
def test_mounted_iff_signalling_tools_and_browser(signalling, browser, mounted):
    names = mounted_names(signalling_tools=signalling, self_model_switch=False, browser=browser)
    assert ("use_browser" in names) is mounted
    assert ("confirm_browser_switch" in names) is mounted


def test_confirm_is_a_never_ruled_mutation():
    """Its card IS the user's approval of a non-preferred account move (the
    request_draft_ready precedent): a card in every mode, never a standing rule."""
    from server.permission_rules.patterns import NEVER_RULED_TOOLS
    spec = SESSION_TOOL_SPECS["confirm_browser_switch"]
    assert spec.tool_class is ToolClass.MUTATION
    assert spec.title == "Switch accounts to use a browser"
    from viberpit import brand
    assert f"{brand.MCP_TOOL_PREFIX}confirm_browser_switch" in NEVER_RULED_TOOLS
    assert "confirm_browser_switch" not in TURN_SIGNAL_NAMES


@pytest.mark.asyncio
async def test_confirm_raises_a_card_even_in_full_auto():
    from viberpit import brand
    from server.sessions.permissions import PermissionRegistry
    reg = PermissionRegistry()
    pid, _fut, _ = await reg.request(
        "s1", "t1", f"{brand.MCP_TOOL_PREFIX}confirm_browser_switch",
        {"deviceId": "d", "account": "beta", "label": "Home PC"},
        mode="full-auto", denylist=[], identity="u@x")
    assert pid is not None


def test_confirm_handler_makes_one_call_with_the_card_input():
    seen = []

    async def confirm(device_id, *, account, label):
        seen.append((device_id, account, label))
        return {"kind": "switch", "message": "m"}
    out = asyncio.run(_tool(_ctx(confirm=confirm), "confirm_browser_switch").handler(
        {"deviceId": "d1", "account": "beta", "label": "Home PC"}))
    assert seen == [("d1", "beta", "Home PC")]
    assert json.loads(out["content"][-1]["text"])["data"]["kind"] == "switch"


@pytest.mark.parametrize("args", [{}, {"deviceId": "d1"}, {"deviceId": "d1", "account": "b"}])
def test_confirm_handler_requires_every_card_field(args):
    async def confirm(*a, **k):
        raise AssertionError("must not be called")
    assert asyncio.run(_tool(_ctx(confirm=confirm), "confirm_browser_switch").handler(
        args)).get("is_error")


def test_default_is_unmounted():
    assert "use_browser" not in mounted_names(signalling_tools=True, self_model_switch=True)


def test_build_respects_browser_tools():
    assert "use_browser" not in [t.name for t in build_session_tools(_ctx(browser_tools=False))]
    assert "use_browser" in [t.name for t in build_session_tools(_ctx())]


def test_handler_makes_one_call_with_the_device_id_and_returns_its_answer():
    seen = []

    async def use_browser(device_id):
        seen.append(device_id)
        return {"kind": "select", "message": 'Call select_browser with deviceId "d1", then continue.',
                "deviceId": "d1", "account": "alpha"}
    out = asyncio.run(_tool(_ctx(use_browser=use_browser)).handler({"deviceId": "d1"}))
    assert seen == ["d1"]
    data = json.loads(out["content"][-1]["text"])["data"]
    assert data["kind"] == "select" and data["deviceId"] == "d1"


def test_handler_passes_none_without_a_device_id():
    seen = []

    async def use_browser(device_id):
        seen.append(device_id)
        return {"kind": "none", "message": "x"}
    asyncio.run(_tool(_ctx(use_browser=use_browser)).handler({}))
    assert seen == [None]


def test_unwired_context_is_an_error_not_a_crash():
    assert asyncio.run(_tool(_ctx()).handler({})).get("is_error")


def test_description_carries_the_agent_guidance():
    d = _tool(_ctx()).description
    assert "select_browser" in d and "AskUserQuestion" in d and "deviceId" in d


def test_instruction_names_use_browser_only_when_mounted():
    from server.sessions.tools.instruction import session_instructions
    on = session_instructions(session_tools=True, signalling_tools=True,
                              self_model_switch=False, browser=True)
    off = session_instructions(session_tools=True, signalling_tools=True,
                               self_model_switch=False)
    assert "`use_browser`" in on and "use_browser" not in off
    assert "`confirm_browser_switch`" in on and "confirm_browser_switch" not in off


def test_claude_append_follows_the_chrome_flag(monkeypatch):
    """The Claude append names `use_browser` exactly when the spawn carries --chrome —
    the same browser_eligible answer the overlay mounted the tool from."""
    monkeypatch.setenv("VIBERPIT_SESSION_TOOLS_ENABLED", "true")
    from server.sessions.claude_sdk_factory import _build_append_string
    assert "`use_browser`" in _build_append_string(browser=True)
    assert "use_browser" not in _build_append_string()


def test_codex_build_tolerates_the_new_name():
    from server.sessions.tools.codex import CodexSessionTools
    tools = CodexSessionTools.build(_ctx())
    assert tools.declares("use_browser")


# --- orchestrator wiring: browser_tools from THE predicate -------------------------------

@pytest.fixture
def _chrome_on(monkeypatch):
    from server.browsers import policy
    from viberpit.account_registry import PROVIDER_ANTHROPIC
    monkeypatch.setenv("VIBERPIT_ENABLE_CLAUDE_IN_CHROME", "true")
    with patch.object(policy, "provider_of", return_value=PROVIDER_ANTHROPIC):
        yield


async def _overlay_ctx(tmp_path, monkeypatch, **create_kw):
    from server.sessions.tools import server as tools_server
    from server.tests.fakes.fake_sdk import FakeSDKClient
    from server.tests.test_assistant_reap import _boot_orch, _capturing_factory, _teardown
    seen: list[SessionToolContext] = []
    real = tools_server.build_session_server

    def capture(ctx):
        seen.append(ctx)
        return real(ctx)
    monkeypatch.setattr(tools_server, "build_session_server", capture)
    clients: list[FakeSDKClient] = []
    orch, patches = await _boot_orch(tmp_path, monkeypatch, _capturing_factory(clients))
    try:
        s = await orch.create_session(name="Code", cwd=str(tmp_path), identity="u@x",
                                      **create_kw)
        ctx = seen[-1]
        names = [t.name for t in build_session_tools(ctx)]
        return ctx, names, s
    finally:
        await _teardown(orch, patches)


@pytest.mark.asyncio
async def test_human_launched_session_gets_use_browser(isolated_db, tmp_path, monkeypatch,
                                                       _chrome_on):
    ctx, names, s = await _overlay_ctx(tmp_path, monkeypatch, launched_by_human=True)
    assert ctx.browser_tools is True and "use_browser" in names
    assert ctx.use_browser is not None and ctx.confirm_browser_switch is not None
    assert "confirm_browser_switch" in names


@pytest.mark.asyncio
async def test_automation_session_has_no_use_browser(isolated_db, tmp_path, monkeypatch,
                                                     _chrome_on):
    ctx, names, _ = await _overlay_ctx(tmp_path, monkeypatch, origin="auto-1",
                                       launched_by_human=True)
    assert ctx.browser_tools is False and "use_browser" not in names


@pytest.mark.asyncio
async def test_flag_off_has_no_use_browser(isolated_db, tmp_path, monkeypatch):
    monkeypatch.setenv("VIBERPIT_ENABLE_CLAUDE_IN_CHROME", "false")
    ctx, names, _ = await _overlay_ctx(tmp_path, monkeypatch, launched_by_human=True)
    assert ctx.browser_tools is False and "use_browser" not in names
