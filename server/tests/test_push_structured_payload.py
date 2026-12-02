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
    # is the ignore rule's doing, not a routing failure.
    await orch._maybe_push("s1", "waiting_input")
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
