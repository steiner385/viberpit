# server/tests/test_attention_frames.py
"""Android Plan 3 Task 2: ``attention`` frames on the orchestrator's lifecycle bus.

Every needs-you alert (``permission_needed``, ``needs_input``, ``decision_needed``) is
also published to ``subscribe_events()`` subscribers as ``{"type": "attention", ...}``
with exactly the Web Push payload's keys, BEFORE rule routing: rules and quiet hours
govern push delivery, not the live feed. A settled card / a left needs-you state
publishes ``{"type": "attention", "kind": "clear", "tag": ...}``.
"""
from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio

from server.sessions.engine import AgentEngine
from server.sessions.types import SessionRecord

SECRET = "sk-live-" + "Q7" * 40  # a long, secret-looking string in a tool input


@pytest_asyncio.fixture
async def db(tmp_path, monkeypatch):
    from server.db import init_db
    url = f"sqlite+aiosqlite:///{tmp_path / 'attention.db'}"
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


def _frames(q: asyncio.Queue) -> list[dict]:
    out: list[dict] = []
    while not q.empty():
        ev = q.get_nowait()
        if ev.get("type") == "attention":
            out.append(ev)
    return out


def _of_kind(items: list[dict], kind: str) -> list[dict]:
    return [p for p in items if p.get("kind") == kind]


async def _ignore_permission_needed() -> None:
    from server.db import db_session
    from server.db.models import NotificationRule
    async with db_session() as s:
        s.add(NotificationRule(enabled=True, event_class="permission_needed",
                               action="ignore", priority=10))
        s.add(NotificationRule(enabled=True, event_class="*", action="push", priority=50))
        await s.commit()


@pytest.mark.asyncio
async def test_permission_card_publishes_attention_frame(db, sink):
    orch = _orch()
    q = orch.subscribe_events()
    perm_id = await _pend(orch, "Bash", {"command": "rm -rf build"})
    [f] = _of_kind(_frames(q), "permission_needed")
    assert f["type"] == "attention"
    assert f["permId"] == perm_id
    assert f["sessionId"] == "s1"
    assert f["tool"] == "Bash"
    assert f["dangerous"] is True
    assert f["tag"] == f"perm:{perm_id}"
    assert f["url"] == "/session/s1"
    assert f["title"] and f["body"]
    assert len(f["body"]) <= 140


@pytest.mark.asyncio
async def test_attention_frame_matches_push_payload(db, sink):
    orch = _orch()
    q = orch.subscribe_events()
    await _pend(orch, "Bash", {"command": "ls"})
    [f] = _of_kind(_frames(q), "permission_needed")
    [p] = _of_kind(sink, "permission_needed")
    assert {k: v for k, v in f.items() if k != "type"} == p


@pytest.mark.asyncio
async def test_permission_frame_published_even_when_push_ignored(db, sink):
    await _ignore_permission_needed()
    orch = _orch()
    q = orch.subscribe_events()
    await _pend(orch, "Bash", {"command": "ls"})
    assert _of_kind(sink, "permission_needed") == []
    assert len(_of_kind(_frames(q), "permission_needed")) == 1


@pytest.mark.asyncio
async def test_settle_publishes_clear_even_when_push_suppressed(db, sink):
    await _ignore_permission_needed()
    orch = _orch()
    q = orch.subscribe_events()
    perm_id = await _pend(orch, "Bash", {"command": "ls"})
    assert orch._registry.resolve(perm_id, "allow", "u@x") is True
    await _drain(orch)
    assert _of_kind(sink, "clear") == []  # nothing was pushed, so nothing to clear
    assert _of_kind(_frames(q), "clear") == [
        {"type": "attention", "kind": "clear", "tag": f"perm:{perm_id}"}]


@pytest.mark.asyncio
async def test_deny_all_publishes_clear(db, sink):
    orch = _orch()
    q = orch.subscribe_events()
    perm_id = await _pend(orch, "Bash", {"command": "ls"})
    assert orch._registry.deny_all("s1") == 1
    await _drain(orch)
    assert _of_kind(_frames(q), "clear") == [
        {"type": "attention", "kind": "clear", "tag": f"perm:{perm_id}"}]


@pytest.mark.asyncio
async def test_hand_back_publishes_needs_input_with_handback_true(db, sink):
    orch = _orch()
    q = orch.subscribe_events()
    orch._records["s1"].hand_back_reason = "which branch should I use?"
    await orch._maybe_push("s1", "handed_back")
    [f] = _of_kind(_frames(q), "needs_input")
    assert f["handBack"] is True
    assert f["sessionId"] == "s1"
    assert f["tag"] == "session:s1:needs"
    [p] = _of_kind(sink, "needs_input")
    assert {k: v for k, v in f.items() if k != "type"} == p
    # Debounced like the push: the same condition does not re-publish.
    await orch._maybe_push("s1", "handed_back")
    assert _of_kind(_frames(q), "needs_input") == []


@pytest.mark.asyncio
async def test_leaving_needs_you_publishes_needs_clear(db, sink):
    orch = _orch()
    q = orch.subscribe_events()
    await orch._maybe_push("s1", "waiting_question")
    assert len(_of_kind(_frames(q), "needs_input")) == 1
    await orch._maybe_push("s1", "in_progress")
    assert _of_kind(_frames(q), "clear") == [
        {"type": "attention", "kind": "clear", "tag": "session:s1:needs"}]
    # Already clear: a second non-needs-you status publishes nothing more.
    await orch._maybe_push("s1", "done")
    assert _of_kind(_frames(q), "clear") == []


@pytest.mark.asyncio
async def test_needs_input_frame_published_even_when_push_ignored(db, sink):
    from server.db import db_session
    from server.db.models import NotificationRule
    async with db_session() as s:
        s.add(NotificationRule(enabled=True, event_class="*", action="ignore", priority=1))
        await s.commit()
    orch = _orch()
    q = orch.subscribe_events()
    await orch._maybe_push("s1", "waiting_question")
    assert sink == []
    assert len(_of_kind(_frames(q), "needs_input")) == 1


@pytest.mark.asyncio
async def test_permission_only_wait_publishes_no_needs_input_frame(db, sink):
    orch = _orch()
    q = orch.subscribe_events()
    await _pend(orch, "Bash", {"command": "ls"})
    await orch._maybe_push("s1", "waiting_input")
    await _drain(orch)
    frames = _frames(q)
    assert len(_of_kind(frames, "permission_needed")) == 1
    assert _of_kind(frames, "needs_input") == []


@pytest.mark.asyncio
async def test_permission_only_wait_unrouted_still_publishes_no_needs_input_frame(db, sink):
    """P2-R4 falls the push back to needs_input when the rules never name
    permission_needed; the frame does not — the permission frame always went out."""
    from server.db import db_session
    from server.db.models import NotificationRule
    async with db_session() as s:
        s.add(NotificationRule(enabled=True, event_class="needs_input", action="push",
                               priority=10))
        await s.commit()
    orch = _orch()
    q = orch.subscribe_events()
    await _pend(orch, "Bash", {"command": "ls"})
    await orch._maybe_push("s1", "waiting_input")
    await _drain(orch)
    assert len(_of_kind(sink, "needs_input")) == 1  # the push fallback still fires
    frames = _frames(q)
    assert len(_of_kind(frames, "permission_needed")) == 1
    assert _of_kind(frames, "needs_input") == []


@pytest.mark.asyncio
async def test_decision_digest_frame_carries_the_product_tag(db, sink, monkeypatch):
    from server.sessions import push as push_mod

    # The builder carries a proposal's id and tag exactly as the push does.
    f = push_mod.attention_frame("decision_needed", "t", "b", url="/roadmap",
                                 session_id=None, kind_fields={"proposalId": "prop-1"})
    assert f["type"] == "attention"
    assert f["proposalId"] == "prop-1"
    assert f["tag"] == "decision:prop-1"

    # The orchestrator's decision digest site publishes before routing; a digest
    # spans a product, so it carries the product tag and no single proposalId.
    async def no_repo(_db, _slug):
        return None
    monkeypatch.setattr("server.pm.repo_project.primary_repo_for_slug", no_repo)
    orch = _orch()
    q = orch.subscribe_events()
    await orch._pm_decision_needed_notify("Decision needed", "kd: 2 held", slug="kd",
                                          url="/roadmap", automation="decision-escalation")
    [frame] = _of_kind(_frames(q), "decision_needed")
    assert frame["product"] == "kd"
    assert frame["tag"] == "decision:product:kd"
    assert "proposalId" not in frame
    [p] = _of_kind(sink, "decision_needed")
    assert {k: v for k, v in frame.items() if k != "type"} == p


@pytest.mark.asyncio
async def test_the_daily_owner_digest_never_replaces_the_urgent_alert(db, sink, monkeypatch):
    """Automation-jobs spec §9.1: the threshold alert stays an urgent alert. The
    daily digest and the alert for one product carry different tags, so a
    same-tick digest cannot replace the alert on the device; the alert's tag is
    unchanged."""
    async def no_repo(_db, _slug):
        return None
    monkeypatch.setattr("server.pm.repo_project.primary_repo_for_slug", no_repo)
    orch = _orch()
    q = orch.subscribe_events()
    await orch._decision_escalation_notify("kd: 2 held", "b", slug="kd", url="/roadmap")
    await orch._owner_digest_notify("kd: today's digest", "b", slug="kd",
                                    url="/roadmap/kd?tab=needs-you",
                                    automation="decision-escalation")
    alert, digest = _of_kind(_frames(q), "decision_needed")
    assert alert["tag"] == "decision:product:kd"
    assert digest["tag"] == "decision:product:kd:digest"
    assert [p["tag"] for p in _of_kind(sink, "decision_needed")] == [
        "decision:product:kd", "decision:product:kd:digest"]


async def _ignore_everything() -> None:
    from server.db import db_session
    from server.db.models import NotificationRule
    async with db_session() as s:
        s.add(NotificationRule(enabled=True, event_class="*", action="ignore", priority=1))
        await s.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("ignored", [False, True])
async def test_child_escalation_publishes_its_needs_input_frame(db, sink, ignored):
    """A child escalated to the human (#2911) is a needs-you like any other: the live
    feed gets the push's own payload, whatever the rules do with the push."""
    if ignored:
        await _ignore_everything()
    orch = _orch("c1", name="child-task")
    q = orch.subscribe_events()
    await orch._escalate_child_to_human("c1", "p1", "its parent has ended")
    [f] = _of_kind(_frames(q), "needs_input")
    assert f["sessionId"] == "c1" and f["handBack"] is True
    assert f["tag"] == "session:c1:needs"
    if ignored:
        assert sink == []
    else:
        [p] = _of_kind(sink, "needs_input")
        assert {k: v for k, v in f.items() if k != "type"} == p


@pytest.mark.asyncio
@pytest.mark.parametrize("ignored", [False, True])
async def test_snooze_ended_publishes_its_needs_input_frame(db, sink, ignored):
    from datetime import datetime, timezone

    from server.sessions.snooze import build_snooze
    if ignored:
        await _ignore_everything()
    orch = _orch()
    orch._records["s1"].snooze = build_snooze(
        until=None, reason="PR #9 to merge", by="user", now=datetime.now(timezone.utc))
    q = orch.subscribe_events()
    assert await orch.wake_session("s1", cause="timer") is True
    [f] = _of_kind(_frames(q), "needs_input")
    assert f["sessionId"] == "s1" and "snooze ended" in f["body"]
    if ignored:
        assert sink == []
    else:
        [p] = _of_kind(sink, "needs_input")
        assert {k: v for k, v in f.items() if k != "type"} == p


@pytest.mark.asyncio
async def test_attention_frame_has_no_tool_input(db, sink):
    orch = _orch()
    q = orch.subscribe_events()
    perm_id = await _pend(orch, "Bash", {"command": f"curl -H 'Authorization: {SECRET}' x"})
    await orch._maybe_push("s1", "waiting_question")
    orch._registry.resolve(perm_id, "deny", "u@x")
    await orch._maybe_push("s1", "in_progress")
    await _drain(orch)
    frames = _frames(q)
    assert len(frames) >= 3
    for frame in frames:
        for value in frame.values():
            assert SECRET not in str(value)
        assert "input" not in frame


@pytest.mark.asyncio
async def test_a_failing_publish_never_raises_into_resolve(db, sink, monkeypatch):
    orch = _orch()

    def boom(_event):
        raise RuntimeError("bus down")

    perm_id = await _pend(orch, "Bash", {"command": "ls"})
    monkeypatch.setattr(orch, "_publish_event", boom)
    assert orch._registry.resolve(perm_id, "allow", "u@x") is True
    await _drain(orch)
    # ... nor into a new card or the needs-you path.
    await _pend(orch, "Bash", {"command": "pwd"})
    await orch._maybe_push("s1", "waiting_question")
    assert len(_of_kind(sink, "permission_needed")) == 2
    assert len(_of_kind(sink, "needs_input")) == 1


def test_attention_clear_frame_shape():
    from server.sessions.push import attention_clear_frame
    assert attention_clear_frame("perm:x") == {"type": "attention", "kind": "clear",
                                               "tag": "perm:x"}


def test_attention_frame_body_is_bounded():
    from server.sessions.push import attention_frame
    f = attention_frame("needs_input", "t", "x" * 500, url=None, session_id="s1",
                        kind_fields=None)
    assert len(f["body"]) <= 140
    assert f["handBack"] is False


# --- status_phase -------------------------------------------------------------

_EXPECTED_PHASE = {
    "in_progress": "working", "condensing": "working", "retrying": "working",
    "waiting_input": "needs_you", "waiting_question": "needs_you",
    "ready_review": "needs_you", "needs_attention": "needs_you",
    "handed_back": "needs_you",
    "done": "finished", "complete": "finished",
    "idle": "other", "waiting_external": "other",
    # orchestrator overlays status.py names but does not derive
    "limited": "other", "ended": "other", "archived": "other",
    "no-such-status": "other", "": "other",
}


@pytest.mark.parametrize("status,phase", sorted(_EXPECTED_PHASE.items()))
def test_status_phase(status, phase):
    from server.sessions.status import status_phase
    assert status_phase(status) == phase


def test_status_phase_covers_every_status_the_module_knows():
    from server.sessions import status as st
    known = (st.ACTIVITY_STATUSES | st.MID_TURN_STATUSES | st.SEEDABLE_STATUSES
             | st.STRUCTURED_HOLD_STATUSES | st.PUSH_STATUSES
             | st.SESSION_FINISHED_STATUSES | {"idle"})
    assert known <= set(_EXPECTED_PHASE)


def test_push_status_sets_have_one_home():
    from server.sessions import orchestrator, status
    assert orchestrator.PUSH_STATUSES is status.PUSH_STATUSES
    assert orchestrator.SESSION_FINISHED_STATUSES is status.SESSION_FINISHED_STATUSES
