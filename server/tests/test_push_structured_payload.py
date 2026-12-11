# server/tests/test_push_structured_payload.py
"""Android Plan 2 Task 1: the push payload carries structured, actionable fields
(``kind``, ``sessionId``, ``tag`` and per-kind keys), permission cards notify as
``permission_needed`` through the one notifier (``notify_event`` + rules, #602), and
a card that is answered clears its notification with a ``clear`` push on the same tag.
"""
from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio

from server.sessions.engine import AgentEngine
from server.sessions.types import SessionRecord

SECRET = "sk-live-" + "Z9" * 40  # a long, secret-looking string in a tool input


@pytest_asyncio.fixture
async def db(tmp_path, monkeypatch):
    from server.db import init_db
    url = f"sqlite+aiosqlite:///{tmp_path / 'push.db'}"
    monkeypatch.setenv("VIBERPIT_DB_URL", url)
    await init_db(url)
    return url


@pytest.fixture
def sink(monkeypatch):
    """Capture every Web Push payload instead of sending it."""
    from server.sessions import push as push_mod
    sent: list[dict] = []

    async def fake_sink(payload, **_kw):
        sent.append(payload)

    monkeypatch.setattr(push_mod, "_webpush_sink", fake_sink)
    monkeypatch.setattr(push_mod.config, "PUSH_WEBHOOK_URL", None)
    return sent


def _orch(session_id: str = "s1", name: str = "my-session"):
    from server.sessions.orchestrator import SessionOrchestrator
    o = SessionOrchestrator(sdk_factory=lambda *a, **k: None)
    o._records[session_id] = SessionRecord(
        id=session_id, name=name, account="acct-a", engine=AgentEngine.CLAUDE_CODE,
        engine_session_id="", cols=80, rows=24, cwd="/tmp", status="idle")
    return o


async def _drain(orch) -> None:
    """Wait for the orchestrator's fire-and-forget notify tasks."""
    for _ in range(5):
        pending = [t for t in orch._bg_tasks if not t.done()]
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)


async def _pend(orch, tool: str, input: dict, session_id: str = "s1") -> str:
    perm_id, _fut, _ = await orch._registry.request(
        session_id, "turn-1", tool, input, mode="interactive",
        denylist=orch._registry.DANGEROUS, identity="u@x")
    assert perm_id is not None
    await _drain(orch)
    return perm_id


def _of_kind(sent: list[dict], kind: str) -> list[dict]:
    return [p for p in sent if p.get("kind") == kind]


@pytest.mark.asyncio
async def test_permission_card_pushes_structured_payload(db, sink):
    orch = _orch()
    perm_id = await _pend(orch, "Bash", {"command": "rm -rf build"})
    [p] = _of_kind(sink, "permission_needed")
    assert p["permId"] == perm_id
    assert p["sessionId"] == "s1"
    assert p["tool"] == "Bash"
    assert p["dangerous"] is True
    assert p["tag"] == f"perm:{perm_id}"
    assert p["url"] == "/session/s1"
    assert p["title"] and p["body"]
    assert len(p["body"]) <= 140


@pytest.mark.asyncio
async def test_read_only_tool_card_is_not_dangerous(db, sink):
    orch = _orch()
    await _pend(orch, "Read", {"file_path": "/tmp/x"})
    [p] = _of_kind(sink, "permission_needed")
    assert p["tool"] == "Read"
    assert p["dangerous"] is False


@pytest.mark.asyncio
async def test_resolving_a_permission_sends_clear(db, sink):
    orch = _orch()
    perm_id = await _pend(orch, "Bash", {"command": "ls"})
    assert orch._registry.resolve(perm_id, "allow", "u@x") is True
    await _drain(orch)
    assert _of_kind(sink, "clear") == [{"kind": "clear", "tag": f"perm:{perm_id}"}]


@pytest.mark.asyncio
async def test_a_card_dismissed_by_deny_all_is_cleared(db, sink):
    orch = _orch()
    perm_id = await _pend(orch, "Bash", {"command": "ls"})
    assert orch._registry.deny_all("s1") == 1
    await _drain(orch)
    assert _of_kind(sink, "clear") == [{"kind": "clear", "tag": f"perm:{perm_id}"}]


@pytest.mark.asyncio
async def test_a_failing_clear_never_raises_into_resolve(db, monkeypatch):
    from server.sessions import push as push_mod

    async def boom(payload, **_kw):
        raise RuntimeError("sink down")

    monkeypatch.setattr(push_mod, "_webpush_sink", boom)
    monkeypatch.setattr(push_mod.config, "PUSH_WEBHOOK_URL", None)
    orch = _orch()
    perm_id = await _pend(orch, "Bash", {"command": "ls"})
    assert orch._registry.resolve(perm_id, "deny", "u@x") is True
    await _drain(orch)


def test_a_settle_hook_that_raises_never_breaks_resolve():
    from server.sessions.permissions import PermissionRegistry

    async def run():
        reg = PermissionRegistry()

        def bad(*_a):
            raise RuntimeError("hook bug")

        reg.on_card = bad
        reg.on_settled = bad
        pid, fut, _ = await reg.request("s1", "t", "Bash", {"command": "ls"},
                                        mode="interactive", denylist=reg.DANGEROUS,
                                        identity="u")
        assert reg.resolve(pid, "allow", "u") is True
        assert fut.result() is True

    asyncio.run(run())


@pytest.mark.asyncio
async def test_permission_needed_respects_rules_ignore(db, sink):
    from server.db import db_session
    from server.db.models import NotificationRule
    async with db_session() as s:
        s.add(NotificationRule(enabled=True, event_class="permission_needed",
                               action="ignore", priority=10))
        s.add(NotificationRule(enabled=True, event_class="*", action="push", priority=50))
        await s.commit()
    orch = _orch()
    await _pend(orch, "Bash", {"command": "ls"})
    assert _of_kind(sink, "permission_needed") == []
    # The rules are live (the catch-all push still delivers), so the silence above
    # is the ignore rule's doing, not a routing failure. (waiting_question: a
    # permission-only waiting_input sends no needs_input, P2-R1.)
    await orch._maybe_push("s1", "waiting_question")
    assert len(_of_kind(sink, "needs_input")) == 1


@pytest.mark.asyncio
async def test_needs_input_payload_has_session_and_tag(db, sink):
    orch = _orch()
    await orch._maybe_push("s1", "waiting_input")
    [p] = _of_kind(sink, "needs_input")
    assert p["sessionId"] == "s1"
    assert p["tag"] == "session:s1:needs"
    assert p["handBack"] is False
    assert p["url"] == "/session/s1"


@pytest.mark.asyncio
async def test_needs_input_from_a_hand_back_is_marked(db, sink):
    orch = _orch()
    orch._records["s1"].hand_back_reason = "which branch should I use?"
    await orch._maybe_push("s1", "handed_back")
    [p] = _of_kind(sink, "needs_input")
    assert p["handBack"] is True


@pytest.mark.asyncio
async def test_decision_needed_payload_has_proposal_id(db, sink):
    from server.sessions import push as push_mod
    await push_mod.notify_event("decision_needed", "t", "b", url="/roadmap",
                                kind_fields={"proposalId": "prop-1"})
    [p] = _of_kind(sink, "decision_needed")
    assert p["proposalId"] == "prop-1"
    assert p["tag"] == "decision:prop-1"


@pytest.mark.asyncio
async def test_a_decision_digest_is_tagged_per_product(db, sink):
    from server.sessions import push as push_mod
    await push_mod.notify_event("decision_needed", "t", "b", kind_fields={"product": "kd"})
    [p] = _of_kind(sink, "decision_needed")
    assert p["tag"] == "decision:product:kd"
    assert "proposalId" not in p


def test_the_daily_digest_tag_differs_from_the_products_alert_tag():
    from server.sessions.push import notification_tag
    alert = notification_tag("decision_needed", None, {"product": "kd"})
    digest = notification_tag("decision_needed", None, {"product": "kd", "digest": True})
    assert alert == "decision:product:kd" and digest == "decision:product:kd:digest"


@pytest.mark.asyncio
async def test_pr_broke_and_session_ended_tags(db, sink):
    from server.sessions import push as push_mod
    await push_mod.notify_event("pr_broke", "t", "b", session_id="s1")
    await push_mod.notify_event("session_ended", "t", "b", session_id="s1")
    assert _of_kind(sink, "pr_broke")[0]["tag"] == "pr:s1"
    assert _of_kind(sink, "session_ended")[0]["tag"] == "session:s1:done"


@pytest.mark.asyncio
async def test_long_bodies_are_bounded(db, sink):
    from server.sessions import push as push_mod
    await push_mod.notify_event("needs_input", "t", "x" * 500, session_id="s1")
    [p] = _of_kind(sink, "needs_input")
    assert len(p["body"]) <= 140


@pytest.mark.asyncio
async def test_payload_has_no_tool_input(db, sink):
    orch = _orch()
    perm_id = await _pend(orch, "Bash", {"command": f"curl -H 'Authorization: {SECRET}' x"})
    orch._registry.resolve(perm_id, "deny", "u@x")
    await _drain(orch)
    assert sink, "expected pushes"
    for payload in sink:
        for value in payload.values():
            assert SECRET not in str(value)
        assert "input" not in payload


@pytest.mark.asyncio
async def test_notify_cleared_bypasses_rules(db, sink):
    from server.db import db_session
    from server.db.models import NotificationRule
    from server.sessions import push as push_mod
    async with db_session() as s:
        s.add(NotificationRule(enabled=True, event_class="*", action="ignore", priority=1))
        await s.commit()
    await push_mod.notify_cleared("perm:abc")
    assert sink == [{"kind": "clear", "tag": "perm:abc"}]


# --- Task 1 fix round -------------------------------------------------------


async def _ignore_permission_needed() -> None:
    from server.db import db_session
    from server.db.models import NotificationRule
    async with db_session() as s:
        s.add(NotificationRule(enabled=True, event_class="permission_needed",
                               action="ignore", priority=10))
        s.add(NotificationRule(enabled=True, event_class="*", action="push", priority=50))
        await s.commit()


@pytest.mark.asyncio
async def test_notify_event_reports_whether_a_web_push_went_out(db, sink):
    from server.sessions import push as push_mod
    assert await push_mod.notify_event("needs_input", "t", "b", session_id="s1") is True
    await _ignore_permission_needed()
    assert await push_mod.notify_event(
        "permission_needed", "t", "b", session_id="s1",
        kind_fields={"permId": "p1"}) is False


@pytest.mark.asyncio
async def test_a_card_suppressed_by_an_ignore_rule_is_not_cleared(db, sink):
    await _ignore_permission_needed()
    orch = _orch()
    perm_id = await _pend(orch, "Bash", {"command": "ls"})
    assert orch._registry.resolve(perm_id, "allow", "u@x") is True
    await _drain(orch)
    # Nothing was shown for this card, so there is nothing to clear: a clear here
    # would surface as a blank popup on a client that shows every push.
    assert _of_kind(sink, "permission_needed") == []
    assert _of_kind(sink, "clear") == []


@pytest.mark.asyncio
async def test_deny_all_of_an_unpushed_card_sends_no_clear(db, sink):
    await _ignore_permission_needed()
    orch = _orch()
    await _pend(orch, "Bash", {"command": "ls"})
    assert orch._registry.deny_all("s1") == 1
    await _drain(orch)
    assert sink == []


@pytest.mark.asyncio
async def test_a_permission_only_wait_sends_no_needs_input(db, sink):
    """P2-R1: a pending card derives ``waiting_input``; its own ``permission_needed``
    push is the alert, so ``needs_input`` must not fire a second notification."""
    orch = _orch()
    await _pend(orch, "Bash", {"command": "ls"})
    await orch._maybe_push("s1", "waiting_input")
    await _drain(orch)
    assert len(_of_kind(sink, "permission_needed")) == 1
    assert _of_kind(sink, "needs_input") == []


@pytest.mark.asyncio
async def test_a_hand_back_ask_alongside_a_card_still_sends_needs_input(db, sink):
    orch = _orch()
    await _pend(orch, "Bash", {"command": "ls"})
    orch._records["s1"].hand_back_reason = "which branch?"
    await orch._maybe_push("s1", "waiting_input")
    [p] = _of_kind(sink, "needs_input")
    assert p["handBack"] is True


@pytest.mark.asyncio
async def test_a_question_alongside_a_card_still_sends_needs_input(db, sink):
    orch = _orch()
    await _pend(orch, "Bash", {"command": "ls"})
    await orch._maybe_push("s1", "waiting_question")
    assert len(_of_kind(sink, "needs_input")) == 1


@pytest.mark.asyncio
async def test_a_permission_wait_re_alerts_once_the_card_is_gone(db, sink):
    """Skipping the permission-only wait must not latch the debounce: a later
    needs-you status (no card) still fires."""
    orch = _orch()
    perm_id = await _pend(orch, "Bash", {"command": "ls"})
    await orch._maybe_push("s1", "waiting_input")
    orch._registry.resolve(perm_id, "allow", "u@x")
    await _drain(orch)
    await orch._maybe_push("s1", "handed_back")
    assert len(_of_kind(sink, "needs_input")) == 1


@pytest.mark.asyncio
async def test_no_push_or_clear_is_spawned_once_stopping(db, sink):
    orch = _orch()
    perm_id = await _pend(orch, "Bash", {"command": "ls"})
    assert len(_of_kind(sink, "permission_needed")) == 1
    # stop() reaps _bg_tasks BEFORE closing drivers, whose deny_all settles cards:
    # a task spawned from that settle would never be reaped.
    orch._shutting_down = True
    assert orch._registry.deny_all("s1") == 1
    await _pend(orch, "Bash", {"command": "pwd"})
    assert [t for t in orch._bg_tasks if not t.done()] == []
    await asyncio.sleep(0)
    assert _of_kind(sink, "clear") == []
    assert len(_of_kind(sink, "permission_needed")) == 1
    assert perm_id not in orch._perm_push_tasks


def test_reserved_payload_keys_win_over_kind_fields():
    from server.sessions.push import _structured_fields
    fields = _structured_fields(
        "permission_needed", "s1",
        {"permId": "p1", "kind": "clear", "sessionId": "other", "tag": "perm:evil"})
    assert fields["kind"] == "permission_needed"
    assert fields["sessionId"] == "s1"
    assert fields["tag"] == "perm:p1"
    assert fields["permId"] == "p1"


def test_reserved_keys_are_dropped_when_there_is_no_own_value():
    from server.sessions.push import _structured_fields
    fields = _structured_fields("automation_error", None,
                                {"sessionId": "other", "tag": "x"})
    assert "sessionId" not in fields and "tag" not in fields


# --- Final fix wave: P2-R4 --------------------------------------------------


async def _rules(*specs: tuple[str, str, str | None]) -> None:
    """Add routing rules as ``(event_class, action, scope_account)``."""
    from server.db import db_session
    from server.db.models import NotificationRule
    async with db_session() as s:
        for i, (event_class, action, account) in enumerate(specs):
            s.add(NotificationRule(enabled=True, event_class=event_class, action=action,
                                   scope_account=account, priority=10 + i))
        await s.commit()


async def _card_then_wait(orch) -> None:
    await _pend(orch, "Bash", {"command": "ls"})
    await orch._maybe_push("s1", "waiting_input")
    await _drain(orch)


@pytest.mark.asyncio
async def test_a_card_under_rules_that_only_route_needs_input_still_alerts(db, sink):
    """P2-R4: ``permission_needed`` is a new class an existing rule set never names, so
    it routes nowhere; the permission-only wait must then fall back to needs_input."""
    await _rules(("needs_input", "push", None))
    orch = _orch()
    await _card_then_wait(orch)
    assert _of_kind(sink, "permission_needed") == []
    assert len(_of_kind(sink, "needs_input")) == 1


@pytest.mark.asyncio
async def test_a_card_under_a_permission_needed_rule_sends_only_that(db, sink):
    await _rules(("permission_needed", "push", None), ("needs_input", "push", None))
    orch = _orch()
    await _card_then_wait(orch)
    assert len(_of_kind(sink, "permission_needed")) == 1
    assert _of_kind(sink, "needs_input") == []


@pytest.mark.asyncio
async def test_a_card_with_no_rules_sends_only_permission_needed(db, sink):
    orch = _orch()
    await _card_then_wait(orch)
    assert len(_of_kind(sink, "permission_needed")) == 1
    assert _of_kind(sink, "needs_input") == []


@pytest.mark.asyncio
async def test_a_card_whose_class_is_ignored_alerts_nothing(db, sink):
    """P2-R2 stands: an explicit ignore on permission_needed is the user's choice."""
    await _rules(("permission_needed", "ignore", None))
    orch = _orch()
    await _card_then_wait(orch)
    assert sink == []


@pytest.mark.asyncio
async def test_a_permission_needed_rule_scoped_elsewhere_falls_back(db, sink):
    """The check runs against the session's own scope, not just the class."""
    await _rules(("permission_needed", "push", "acct-b"), ("needs_input", "push", None))
    orch = _orch()
    await _card_then_wait(orch)
    assert _of_kind(sink, "permission_needed") == []
    assert len(_of_kind(sink, "needs_input")) == 1


# --- Final fix wave: P2-R5 --------------------------------------------------


@pytest.mark.parametrize("stem", ["request_unverified_deploy", "request_draft_ready"])
@pytest.mark.asyncio
async def test_a_governance_grant_card_is_dangerous(db, sink, stem):
    """P2-R5: approving one of these cards grants a deploy / a PR's readiness, so the
    phone must require unlock — the server says so in the payload; the app keeps no
    classifier of its own."""
    from viberpit.brand import MCP_TOOL_PREFIX
    orch = _orch()
    tool = f"{MCP_TOOL_PREFIX}{stem}"
    await _pend(orch, tool, {"reason": "ship it", "repo": "o/r", "number": 1})
    [p] = _of_kind(sink, "permission_needed")
    assert p["tool"] == tool
    assert p["dangerous"] is True


def test_unlock_classification_is_the_registrys_own():
    from viberpit.brand import LEGACY_MCP_TOOL_PREFIX, MCP_TOOL_PREFIX

    from server.sessions.permissions import PermissionRegistry
    assert PermissionRegistry.requires_unlock("Bash")
    assert not PermissionRegistry.requires_unlock("Read")
    for prefix in (MCP_TOOL_PREFIX, LEGACY_MCP_TOOL_PREFIX):
        assert PermissionRegistry.requires_unlock(f"{prefix}request_draft_ready")
        # A MUTATION tool still raises a card, but its approval grants nothing.
        assert not PermissionRegistry.requires_unlock(f"{prefix}create_session")
    assert not PermissionRegistry.requires_unlock("mcp__other__request_draft_ready")
