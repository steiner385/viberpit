"""A session whose worktree only one host can open (session d6b6e821, 2026-12-11).

rocky's event loop stalled for 5 min; the primary declared it dead and adopted its
sessions to thready. One of them sat in a managed worktree on a branch that was never
pushed, so thready could not rebuild the tree: no driver could ever start there
(``worktree.missing``), so prompts, reload and rotate all failed — while rocky, back
three minutes later, held the intact tree and skipped the row as "owned elsewhere".

Two halves, ``server/sessions/adoption.py``:

* the adoption pass leaves such a session on its host (``worktree_pinned``), and does
  not fence a host owning nothing else;
* a host holding one anyway (adopted before this fix, or its branch fetch failed) hands
  it back to the source once that is heartbeating (``hand_back``) — at pickup, and on
  the attach / reload / rotate that would otherwise fail — and the source's pickup
  installs it there.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select as sa_select, update as sa_update

from server.db import db_session
from server.db.models import Host, HostHeartbeat, Session as DbSession
from server.sessions import adoption, host_heartbeat, provenance
from server.sessions.orchestrator import SessionOrchestrator
from server.sessions.types import SYSTEM_IDENTITY
from server.tests.fakes.fake_factory import fake_sdk_factory
from viberpit import worktrees

DEAD_AFTER = 300.0


async def _age(host: str, seconds: float) -> None:
    async with db_session() as db:
        await db.execute(sa_update(HostHeartbeat).where(HostHeartbeat.host == host)
                         .values(beat_at=datetime.utcnow() - timedelta(seconds=seconds)))


async def _row(sid: str) -> DbSession:
    async with db_session() as db:
        return (await db.execute(sa_select(DbSession).where(DbSession.id == sid))).scalar_one()


async def _moved(sid: str) -> list[dict]:
    return [e["detail"] for e in await provenance.list_events(sid)
            if e["kind"] == provenance.MOVED_HOST]


def _orch(monkeypatch, name: str, role: str = "worker") -> SessionOrchestrator:
    monkeypatch.setenv("VIBERPIT_HOST_NAME", name)
    monkeypatch.setenv("VIBERPIT_DAEMON_ROLE", role)
    return SessionOrchestrator(sdk_factory=fake_sdk_factory(), poll_interval=9999.0)


async def _managed_cwd(orch: SessionOrchestrator, sid: str) -> str:
    """A managed worktree path (under this orchestrator's worktrees base) — absent."""
    root = await orch._effective_repo_root()
    return str(worktrees.worktrees_base(root) / "repo" / sid)


async def _session(sid: str, *, host: str, cwd: str, status: str = "idle", **kw) -> None:
    fields = dict(id=sid, name=f"goal {sid}", account_name="acct", engine="claude_code",
                  engine_session_id=f"c-{sid}", status=status, cwd=cwd, host=host,
                  repo="o/r", branch=f"b-{sid}")
    fields.update(kw)
    async with db_session() as db:
        db.add(DbSession(**fields))


def _origin(monkeypatch, *, pushed: set[str] | None = None, readable: bool = True) -> None:
    """Stub the origin check: branches in *pushed* exist; others were never pushed."""
    def branch_on_remote(url, branch):
        if not readable:
            raise worktrees.RemoteUnreadable("offline")
        return branch in (pushed or set())
    monkeypatch.setattr(worktrees, "branch_on_remote", branch_on_remote)


def _no_branch_here(monkeypatch) -> None:
    """This host cannot fetch the branch (it is on no origin): never touches the net."""
    async def ensure_branch_here(orch, rec):
        return adoption._tree_here(rec)
    monkeypatch.setattr(adoption, "_ensure_branch_here", ensure_branch_here)


# ── the pass leaves a pinned session where its worktree is ───────────────────────────

@pytest.mark.asyncio
async def test_a_host_owning_only_pinned_sessions_is_not_fenced(isolated_db, monkeypatch):
    orch = _orch(monkeypatch, "thready", role="primary")
    try:
        fence = await host_heartbeat.register("rocky")
        await host_heartbeat.register("thready")
        await _age("rocky", 999)
        async with db_session() as db:
            db.add(Host(name="thready", endpoint="https://thready:8443", enabled=True,
                        healthy=True, active_sessions=0, max_sessions=6))
        await _session("d6", host="rocky", cwd=await _managed_cwd(orch, "d6"),
                       status="waiting_external")
        _origin(monkeypatch, pushed=set())                  # b-d6 never pushed
        hb = (await host_heartbeat.snapshot()).hosts["rocky"]

        assert await adoption.adopt_host(orch, hb, dead_after_s=DEAD_AFTER) == 0

        row = await _row("d6")
        assert (row.host, row.adopted_from, row.moved_from) == ("rocky", None, None)
        assert (await host_heartbeat.snapshot()).hosts["rocky"].fence == fence  # not fenced
        assert await provenance.list_events("d6") == []
    finally:
        await orch.stop()


@pytest.mark.asyncio
async def test_mixed_host_is_fenced_and_only_portable_sessions_move(isolated_db, monkeypatch):
    orch = _orch(monkeypatch, "thready", role="primary")
    try:
        fence = await host_heartbeat.register("rocky")
        await host_heartbeat.register("thready")
        await _age("rocky", 999)
        async with db_session() as db:
            db.add(Host(name="thready", endpoint="https://thready:8443", enabled=True,
                        healthy=True, active_sessions=0, max_sessions=6))
        await _session("pinned", host="rocky", cwd=await _managed_cwd(orch, "pinned"))
        await _session("pushed", host="rocky", cwd=await _managed_cwd(orch, "pushed"))
        await _session("scratch", host="rocky", cwd="/tmp/scratch-x")   # not managed
        _origin(monkeypatch, pushed={"b-pushed"})
        hb = (await host_heartbeat.snapshot()).hosts["rocky"]

        assert await adoption.adopt_host(orch, hb, dead_after_s=DEAD_AFTER) == 2

        assert (await host_heartbeat.snapshot()).hosts["rocky"].fence == fence + 1
        assert (await _row("pinned")).host == "rocky"
        assert (await _row("pinned")).adopted_from is None
        assert (await _row("pushed")).host == "thready"
        assert (await _row("scratch")).host == "thready"
    finally:
        await orch.stop()


@pytest.mark.asyncio
async def test_an_origin_that_cannot_answer_counts_as_pinned(isolated_db, monkeypatch):
    orch = _orch(monkeypatch, "thready", role="primary")
    try:
        await _session("x", host="rocky", cwd=await _managed_cwd(orch, "x"))
        _origin(monkeypatch, readable=False)
        assert await adoption.worktree_pinned(orch, await _row("x")) is True
        await _session("y", host="rocky", cwd="/tmp/unmanaged-y")
        assert await adoption.worktree_pinned(orch, await _row("y")) is False
        await _session("z", host="rocky", cwd=await _managed_cwd(orch, "z"), branch=None)
        assert await adoption.worktree_pinned(orch, await _row("z")) is False
        # Nothing of a queued session ran there: the shared drain starts it anywhere.
        await _session("q", host="rocky", cwd=await _managed_cwd(orch, "q"), status="queued")
        assert await adoption.worktree_pinned(orch, await _row("q")) is False
    finally:
        await orch.stop()


# ── hand_back: the adopting host returns what it cannot open ─────────────────────────

async def _stranded_on_thready(orch, sid: str = "d6", **kw) -> None:
    """The incident's row: adopted rocky → thready, then parked by thready's refusals."""
    fields = {"status": "needs_attention", "paused_reason": "worktree_missing", **kw}
    await _session(sid, host="thready", cwd=await _managed_cwd(orch, sid),
                   moved_from="rocky", **fields)
    await provenance.record(sid, provenance.INTERRUPTED, {
        "kind": "host_lost", "fromStatus": "waiting_external", "host": "rocky"})


@pytest.mark.asyncio
async def test_hand_back_restamps_to_a_heartbeating_source_for_its_pickup(
        isolated_db, monkeypatch):
    orch = _orch(monkeypatch, "thready")
    try:
        await host_heartbeat.register("rocky")
        await _stranded_on_thready(orch)
        rec = orch._install_row(await _row("d6"))
        _no_branch_here(monkeypatch)

        assert await adoption.stranded_here(orch, rec) is True
        assert await adoption.hand_back(orch, rec, trigger="reload") == "rocky"

        row = await _row("d6")
        assert (row.host, row.moved_from, row.adopted_from) == ("rocky", "thready", "thready")
        assert (row.status, row.paused_reason) == ("idle", None)   # thready's park cleared
        assert await _moved("d6") == [{"from": "thready", "to": "rocky",
                                       "reason": "worktree_unavailable",
                                       "resume": "handed_back", "trigger": "reload"}]
        assert "d6" not in orch._records                            # a worker forgets it
    finally:
        await orch.stop()


@pytest.mark.asyncio
async def test_hand_back_keeps_the_session_while_the_source_is_dead(isolated_db, monkeypatch):
    orch = _orch(monkeypatch, "thready")
    try:
        await host_heartbeat.register("rocky")
        await _age("rocky", 999)
        await _stranded_on_thready(orch)
        rec = orch._install_row(await _row("d6"))
        assert await adoption.hand_back(orch, rec, trigger="reload") is None
        assert (await _row("d6")).host == "thready"
        assert "d6" in orch._records
    finally:
        await orch.stop()


@pytest.mark.asyncio
async def test_a_returned_session_is_never_bounced_back_again(isolated_db, monkeypatch):
    """One hop: if the source turns out not to have the tree either, it must not hand the
    session straight back to the host that just returned it."""
    rocky = _orch(monkeypatch, "rocky")
    try:
        await host_heartbeat.register("thready")
        await _session("d6", host="rocky", cwd=await _managed_cwd(rocky, "d6"),
                       moved_from="thready")
        await provenance.record("d6", provenance.MOVED_HOST, {
            "from": "thready", "to": "rocky", "reason": "worktree_unavailable",
            "resume": "handed_back"})
        rec = rocky._install_row(await _row("d6"))
        assert await adoption.hand_back(rocky, rec, trigger="attach") is None
        assert (await _row("d6")).host == "rocky"
        # A later host loss starts a new episode: the guard no longer applies.
        await provenance.record("d6", provenance.INTERRUPTED, {
            "kind": "host_lost", "fromStatus": "idle", "host": "thready"})
        assert await adoption._handed_back_to("d6") is None
    finally:
        await rocky.stop()


@pytest.mark.asyncio
async def test_a_session_whose_tree_is_here_is_not_stranded(isolated_db, monkeypatch, tmp_path):
    orch = _orch(monkeypatch, "thready")
    try:
        await _stranded_on_thready(orch)
        rec = orch._install_row(await _row("d6"))
        rec.cwd = str(tmp_path)
        (tmp_path / ".git").write_text("gitdir: /x")
        assert await adoption.stranded_here(orch, rec) is False
    finally:
        await orch.stop()


# ── the pickup on both ends ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_target_pickup_hands_a_stranded_session_back_without_building(
        isolated_db, monkeypatch):
    orch = _orch(monkeypatch, "thready")
    built: list[str] = []

    async def ensure_driver(sid, identity=SYSTEM_IDENTITY):
        built.append(sid)
        return None
    orch.ensure_driver = ensure_driver            # type: ignore[assignment,method-assign]
    try:
        await host_heartbeat.register("rocky")     # back already (a 3-minute stall)
        await _session("d6", host="thready", cwd=await _managed_cwd(orch, "d6"),
                       adopted_from="rocky", moved_from="rocky")
        await provenance.record("d6", provenance.INTERRUPTED, {
            "kind": "host_lost", "fromStatus": "in_progress", "host": "rocky"})
        _no_branch_here(monkeypatch)

        assert await adoption.pickup_adopted(orch) == 1

        assert built == []
        row = await _row("d6")
        assert (row.host, row.adopted_from) == ("rocky", "thready")
        assert "d6" not in orch._records
    finally:
        await orch.stop()


@pytest.mark.asyncio
async def test_source_pickup_installs_the_returned_session_with_an_honest_notice(
        isolated_db, monkeypatch, tmp_path):
    rocky = _orch(monkeypatch, "rocky")
    built: list[str] = []

    async def ensure_driver(sid, identity=SYSTEM_IDENTITY):
        built.append(sid)
        return None
    rocky.ensure_driver = ensure_driver           # type: ignore[assignment,method-assign]
    rocky._find_transcript = lambda d, c, cwd=None: f"{d}/{c}.jsonl"  # type: ignore[method-assign]
    try:
        tree = tmp_path / "wt"
        tree.mkdir()
        (tree / ".git").write_text("gitdir: /x")     # the tree rocky never lost
        await _session("d6", host="rocky", cwd=str(tree), adopted_from="thready",
                       moved_from="thready")
        await provenance.record("d6", provenance.INTERRUPTED, {
            "kind": "host_lost", "fromStatus": "in_progress", "host": "rocky"})
        await provenance.record("d6", provenance.MOVED_HOST, {
            "from": "thready", "to": "rocky", "reason": "worktree_unavailable",
            "resume": "handed_back"})

        assert await adoption.pickup_adopted(rocky) == 1

        assert built == []                      # waits for its next prompt, no nudge
        assert "d6" in rocky._records and rocky._records["d6"].host == "rocky"
        assert rocky._records["d6"].engine_session_id == "c-d6"     # resumes its transcript
        (notice,) = rocky._pending_prompt_preambles["d6"]
        assert "could not open its worktree" in notice and "back on rocky" in notice
        assert (await _moved("d6"))[0] == {"from": "thready", "to": "rocky",
                                           "reason": "worktree_unavailable",
                                           "resume": "deferred", "fromStatus": "in_progress"}
        assert (await _row("d6")).adopted_from is None
    finally:
        await rocky.stop()


# ── reload / rotate / attach on the host that cannot open it ─────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["reload_session", "rotate_to_best"])
async def test_reload_and_rotate_hand_back_and_raise_the_rerouting_error(
        isolated_db, monkeypatch, call):
    """The edge reroutes on "No session with id" (``FleetOrchestrator._reroute``): the
    user's reload / rotate lands on rocky instead of failing no_driver /
    skipped:reassign_failed on thready."""
    from server.sessions.fleet_orchestrator import _is_unknown_session_error
    orch = _orch(monkeypatch, "thready")
    try:
        await host_heartbeat.register("rocky")
        await _stranded_on_thready(orch)
        orch._install_row(await _row("d6"))
        _no_branch_here(monkeypatch)

        with pytest.raises(KeyError) as exc:
            await getattr(orch, call)("d6", SYSTEM_IDENTITY)

        assert _is_unknown_session_error(exc.value)
        assert "No session with id" in str(exc.value)
        assert (await _row("d6")).host == "rocky"
    finally:
        await orch.stop()


@pytest.mark.asyncio
async def test_reload_on_the_receiving_host_loads_the_row_it_has_not_installed(
        isolated_db, monkeypatch, tmp_path):
    """The rerouted reload can beat rocky's pickup tick: it must load the row stamped
    for rocky, not answer skipped:not-found."""
    rocky = _orch(monkeypatch, "rocky")
    swaps: list[str] = []

    async def reassign(record, account, *, reason, replay_last_prompt=True, **_kw):
        swaps.append(reason)
        rocky._drivers[record.id] = object()
        return "rotated"
    rocky._reassign = reassign                    # type: ignore[assignment,method-assign]
    try:
        tree = tmp_path / "wt"
        tree.mkdir()
        (tree / ".git").write_text("gitdir: /x")
        await _session("d6", host="rocky", cwd=str(tree), adopted_from="thready",
                       moved_from="thready")
        assert "d6" not in rocky._records

        assert await rocky.reload_session("d6", SYSTEM_IDENTITY) == "reloaded"
        assert swaps == ["reload"]
    finally:
        rocky._drivers.clear()
        await rocky.stop()


@pytest.mark.asyncio
async def test_attach_on_the_host_that_cannot_open_it_hands_it_back(isolated_db, monkeypatch):
    """send_prompt's recovery is the bridge's ensure_driver + resend: a None after the
    hand-back makes the edge reroute (ensure_driver is in ``_NONE_MEANS_UNKNOWN``)."""
    from server.sessions.fleet_orchestrator import _NONE_MEANS_UNKNOWN
    assert "ensure_driver" in _NONE_MEANS_UNKNOWN
    orch = _orch(monkeypatch, "thready")
    try:
        await host_heartbeat.register("rocky")
        await _stranded_on_thready(orch, status="idle", paused_reason=None)
        _no_branch_here(monkeypatch)

        assert await orch.ensure_driver("d6", SYSTEM_IDENTITY) is None

        assert (await _row("d6")).host == "rocky"
        assert "d6" not in orch._records
        assert (await _moved("d6"))[0]["trigger"] == "attach"
    finally:
        await orch.stop()
