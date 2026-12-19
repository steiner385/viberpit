"""Which sessions get Claude in Chrome — the ONE predicate (spawn flag and tool mount)."""
from __future__ import annotations

from server.config import get_settings
from server.sessions.child_sessions import steering_parent
from server.sessions.engine import AgentEngine
from server.sessions.types import SessionRecord, is_assistant
from viberpit.account_registry import PROVIDER_ANTHROPIC, UnknownAccountError
from viberpit.accounts import provider_of

#: Tool-name prefix of the Claude in Chrome MCP server (name confirmed by the spike). The
#: permission registry exempts it from the blanket ``mcp__`` auto-allow.
CHROME_TOOL_PREFIX = "mcp__claude-in-chrome__"


def browser_eligible(rec: SessionRecord, *, enabled: bool | None = None) -> bool:
    """Flag on, positively marked ``launched_by_human`` (deny by default), ``origin`` NULL, Claude engine, Anthropic account, not the
    assistant drawer, not a dispatched child (forks stay eligible). An unknown account is ineligible rather than an error."""
    if enabled is None:
        enabled = get_settings().claude_in_chrome_enabled
    if not enabled or getattr(rec, "launched_by_human", None) is not True:
        return False
    if rec.origin is not None or is_assistant(rec):
        return False
    if steering_parent(rec) is not None:  # dispatched child; a fork has none
        return False
    if rec.engine != AgentEngine.CLAUDE_CODE:
        return False
    try:
        return provider_of(rec.account) == PROVIDER_ANTHROPIC
    except UnknownAccountError:
        return False
