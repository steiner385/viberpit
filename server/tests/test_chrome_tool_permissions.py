"""Claude in Chrome tools follow the session's permission mode, not the blanket mcp__ trust."""
from __future__ import annotations

import asyncio

from server.browsers.policy import CHROME_TOOL_PREFIX
from server.sessions.permissions import PermissionRegistry

NAV = f"{CHROME_TOOL_PREFIX}navigate"


class _Gate:
    def __init__(self, hit) -> None:
        self._hit = hit

    async def match(self, session_id, tool, input):
        return self._hit

    def suggestions(self, session_id, tool, input):
        return []


def _req(tool, mode, gate=None):
    reg = PermissionRegistry()
    reg.rule_gate = gate

    async def run():
        pid, fut, _ = await reg.request("s1", "t1", tool, {}, mode=mode,
                                        denylist=PermissionRegistry.DANGEROUS, identity="me")
        verdict = fut.result() if fut.done() else None
        if pid is not None:
            reg.resolve(pid, "deny", "me")
            await fut
        return pid, verdict
    return asyncio.run(run())


def test_chrome_tool_pends_a_card_in_interactive():
    pid, _ = _req(NAV, "interactive")
    assert pid is not None


def test_other_mcp_tool_is_still_auto_allowed_in_interactive():
    assert _req("mcp__other__x", "interactive") == (None, True)


def test_chrome_tool_allowed_in_full_auto():
    assert _req(NAV, "full-auto") == (None, True)


def test_standing_rule_allows_chrome_tool_in_interactive():
    assert _req(NAV, "interactive", _Gate(object())) == (None, True)
