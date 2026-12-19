"""`use_browser_for_session` and the after-turn account switch it schedules (Task 5).

A bare ``SessionOrchestrator`` (``__new__``) over an isolated DB, the
``test_manual_switch_and_pin`` / ``test_session_snooze`` harness shape: the browser
directory, the account store and the prompt/switch seams are recorded, not real."""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

import server.sessions.orchestrator as orch_mod
from server.browsers import directory as dir_mod
from server.browsers.probe import Browser, ProbeResult
from server.browsers.resolve import browser_ready_prompt, switch_failed_prompt
from server.sessions.engine import AgentEngine
from server.sessions.types import SessionRecord

MINE = Browser("d-mine", "Work Mac", "darwin", 1000, "alpha")
OTHER = Browser("d-other", "Home PC", "win32", 2000, "beta")
OTHER2 = Browser("d-other2", "Studio", "linux", 3000, "gamma")


def _rec(**kw) -> SessionRecord:
    base = dict(id="s1", name="n", account="alpha", engine=AgentEngine.CLAUDE_CODE,
                engine_session_id="e", cols=80, rows=24, cwd="/tmp", launched_by_human=True)
    base.update(kw)
    return SessionRecord(**base)


class _Driver:
    awaiting_user_input = False

    async def aclose(self):
        pass


class _H:
    def __init__(self, rec, monkeypatch, *, results, preferred=None, enabled=None,
                 capable=None, dead=(), switch_result="rotated"):
        o = orch_mod.SessionOrchestrator.__new__(orch_mod.SessionOrchestrator)
        o._records = {rec.id: rec}
        o._drivers = {rec.id: _Driver()}
        o._pending_browser_switch = {}
        self.o, self.rec = o, rec
        self.prompts: list[tuple[str, str, dict]] = []
        self.switches: list[tuple[str, str]] = []
        self.spawned: list = []
        names = sorted({r.account for r in results} | {rec.account})
        enabled = set(names if enabled is None else enabled)
        capable = set(names if capable is None else capable)
        monkeypatch.setattr(orch_mod, "browser_eligible", lambda r, **k: True)
        monkeypatch.setattr("viberpit.accounts.list_accounts",
                            lambda: [{"name": n, "enabled": n in enabled} for n in names])
        monkeypatch.setattr(orch_mod, "_eligible_enabled_accounts",
                            lambda **_k: sorted(capable & enabled))
        o._account_is_dead = lambda account, model=None: account in dead

        async def accts(_n=None):
            return [r.account for r in results], []

        async def probe(account):
            return next(r for r in results if r.account == account)
        monkeypatch.setattr(dir_mod, "select_accounts", accts)
        monkeypatch.setattr(dir_mod, "_directory", dir_mod.BrowserDirectory(probe=probe))

        async def pref():
            return preferred
        o._preferred_browser = pref

        async def switch(sid, account, **kw):
            self.switches.append((sid, account))
            return switch_result
        o.switch_account_manual = switch

        async def ensure_driver(sid, identity=None):
            return o._drivers.get(sid) or _Driver()
        o.ensure_driver = ensure_driver

        async def send_prompt(sid, text, *a, **k):
            self.prompts.append((sid, text, k))
            return "sent"
        o.send_prompt = send_prompt
        o._spawn = lambda coro, **kw: self.spawned.append(coro)

    async def use(self, device_id=None):
        return await self.o.use_browser_for_session("s1", device_id, identity="u@x")

    async def confirm(self, device_id, account, label):
        return await self.o.confirm_browser_switch_for_session(
            "s1", device_id, account=account, label=label, identity="u@x")

    async def run_spawned(self):
        while self.spawned:
            await self.spawned.pop(0)


def _results(*bs, error=None, accounts=("alpha", "beta")):
    return [ProbeResult(a, tuple(b for b in bs if b.account == a), error) for a in accounts]


def _pref(b):
    return {"deviceId": b.device_id, "account": b.account, "label": b.name, "online": False}


async def _audits(kind="browser.use"):
    from server.db import db_session
    from server.db.models import AuditEvent
    async with db_session() as db:
        rows = (await db.execute(
            select(AuditEvent).where(AuditEvent.type == kind))).scalars()
        return [r.detail for r in rows]


# --- resolution answers -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_preferred_on_own_account_selects_and_records_no_switch(isolated_db, monkeypatch):
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER), preferred=_pref(MINE))
    out = await h.use()
    assert out == {"kind": "select", "deviceId": "d-mine", "account": "alpha",
                   "label": "Work Mac",
                   "message": 'Call select_browser with deviceId "d-mine", then continue.'}
    assert h.o._pending_browser_switch == {}
    [data] = await _audits()
    assert {k: data[k] for k in ("device_id", "account", "switched", "asked", "confirmed")} == {
        "device_id": "d-mine", "account": "alpha", "switched": False, "asked": False,
        "confirmed": False}


@pytest.mark.asyncio
async def test_preferred_on_other_account_records_a_pending_switch(isolated_db, monkeypatch):
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER), preferred=_pref(OTHER))
    out = await h.use()
    assert out["kind"] == "switch" and out["account"] == "beta" and out["deviceId"] == "d-other"
    assert "End your turn now" in out["message"]
    assert h.o._pending_browser_switch == {"s1": "beta"}
    [data] = await _audits()
    assert data["switched"] is True and data["asked"] is False and data["account"] == "beta"


@pytest.mark.asyncio
async def test_preferred_offline_asks_with_candidates(isolated_db, monkeypatch):
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER),
           preferred={"deviceId": "gone", "account": "alpha", "label": "Old", "online": False})
    out = await h.use()
    assert out["kind"] == "ask" and "AskUserQuestion" in out["message"]
    assert [c["deviceId"] for c in out["candidates"]] == ["d-mine", "d-other"]
    [data] = await _audits()
    assert data["asked"] is True and data["switched"] is False and data["device_id"] is None


@pytest.mark.asyncio
async def test_no_browsers_is_none(isolated_db, monkeypatch):
    h = _H(_rec(), monkeypatch, results=_results())
    out = await h.use()
    assert out["kind"] == "none" and "No browser is connected" in out["message"]


@pytest.mark.asyncio
async def test_every_probe_failing_returns_the_error_promptly(isolated_db, monkeypatch):
    h = _H(_rec(), monkeypatch, results=_results(error="unsupported: no claude binary"))
    out = await h.use()
    assert out == {"kind": "error",
                   "message": "Could not check for browsers: unsupported: no claude binary"}


@pytest.mark.asyncio
async def test_ineligible_session_is_told_so(isolated_db, monkeypatch):
    h = _H(_rec(), monkeypatch, results=_results(MINE), preferred=_pref(MINE))
    monkeypatch.setattr(orch_mod, "browser_eligible", lambda r, **k: False)
    out = await h.use()
    assert out["kind"] == "error" and h.o._pending_browser_switch == {}


# --- switch_block reasons -----------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("rec_kw,h_kw,reason", [
    ({"account_pinned": True}, {}, "pinned to another account"),
    ({}, {"enabled": ["alpha"]}, "account disabled"),
    ({}, {"dead": ["beta"]}, "account at its usage limit"),
    ({}, {"capable": ["alpha"]}, "account can't run this session"),
])
async def test_blocked_switch_asks_with_the_reason(isolated_db, monkeypatch, rec_kw, h_kw,
                                                   reason):
    h = _H(_rec(**rec_kw), monkeypatch, results=_results(MINE, OTHER), preferred=_pref(OTHER),
           **h_kw)
    out = await h.use()
    assert out["kind"] == "ask" and h.o._pending_browser_switch == {}
    by_id = {c["deviceId"]: c for c in out["candidates"]}
    assert by_id["d-other"]["unavailable"] == reason
    assert "unavailable" not in by_id["d-mine"]


@pytest.mark.asyncio
async def test_pinned_session_with_browser_on_its_own_account_selects(isolated_db, monkeypatch):
    h = _H(_rec(account_pinned=True), monkeypatch, results=_results(MINE, OTHER),
           preferred=_pref(MINE))
    assert (await h.use())["kind"] == "select"


# --- the after-turn switch -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_idle_status_switches_once_then_sends_browser_ready(isolated_db, monkeypatch):
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER), preferred=_pref(OTHER))
    await h.use()
    h.o._maybe_apply_browser_switch("s1", "in_progress")
    assert h.spawned == [], "mid-turn: wait for the turn to end"
    h.o._maybe_apply_browser_switch("s1", "done")
    h.o._maybe_apply_browser_switch("s1", "done")
    await h.run_spawned()
    assert h.switches == [("s1", "beta")]
    assert [(sid, text) for sid, text, _ in h.prompts] == [("s1", browser_ready_prompt("beta"))]
    assert h.prompts[0][2].get("replayable") is False
    assert h.o._pending_browser_switch == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("result", ["rotated", "failed"])
async def test_the_after_turn_switch_is_audited(isolated_db, monkeypatch, result):
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER), preferred=_pref(OTHER),
           switch_result=result)
    await h.use()
    h.o._maybe_apply_browser_switch("s1", "done")
    await h.run_spawned()
    assert await _audits("browser.switch") == [
        {"session_id": "s1", "account": "beta", "result": result}]


@pytest.mark.asyncio
async def test_a_pending_permission_card_defers_the_switch(isolated_db, monkeypatch):
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER), preferred=_pref(OTHER))
    await h.use()
    h.o._drivers["s1"].awaiting_user_input = True
    h.o._maybe_apply_browser_switch("s1", "waiting_input")
    assert h.spawned == [] and "s1" in h.o._pending_browser_switch


@pytest.mark.asyncio
async def test_two_calls_in_one_turn_apply_only_the_last_once(isolated_db, monkeypatch):
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER, OTHER2,
                                                 accounts=("alpha", "beta", "gamma")))
    await h.confirm("d-other", "beta", "Home PC")
    await h.confirm("d-other2", "gamma", "Studio")
    h.o._maybe_apply_browser_switch("s1", "done")
    h.o._maybe_apply_browser_switch("s1", "done")
    await h.run_spawned()
    assert h.switches == [("s1", "gamma")]
    assert len(h.prompts) == 1


@pytest.mark.asyncio
async def test_a_later_select_drops_an_earlier_pending_switch(isolated_db, monkeypatch):
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER))
    await h.confirm("d-other", "beta", "Home PC")
    assert "s1" in h.o._pending_browser_switch
    await h.use("d-mine")
    h.o._maybe_apply_browser_switch("s1", "done")
    assert h.spawned == [] and h.switches == []


@pytest.mark.asyncio
@pytest.mark.parametrize("result", ["rotated_new_thread", "failed", "unsupported"])
async def test_a_switch_that_did_not_happen_says_so(isolated_db, monkeypatch, result):
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER), preferred=_pref(OTHER),
           switch_result=result)
    await h.use()
    h.o._maybe_apply_browser_switch("s1", "done")
    await h.run_spawned()
    [(_, text, _k)] = h.prompts
    assert text == switch_failed_prompt("beta", result)
    assert text != browser_ready_prompt("beta")


@pytest.mark.asyncio
async def test_preferred_gone_after_the_switch_is_asked_for_again(isolated_db, monkeypatch):
    """Review focus 1: the continue prompt never names a device; the next use_browser
    re-resolves, and a preferred browser that dropped off the bridge becomes an ask."""
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER), preferred=_pref(OTHER))
    await h.use()
    h.o._maybe_apply_browser_switch("s1", "done")
    await h.run_spawned()
    assert "select_browser" not in h.prompts[0][1] and "d-other" not in h.prompts[0][1]
    h.rec.account = "beta"
    dir_mod._directory = dir_mod.BrowserDirectory(probe=lambda a: _ok_empty(a))
    out = await h.use()
    assert out["kind"] in ("ask", "none")


async def _ok_empty(account):
    await asyncio.sleep(0)
    return ProbeResult(account, (), None)


@pytest.mark.asyncio
async def test_a_switch_raising_still_tells_the_session(isolated_db, monkeypatch):
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER), preferred=_pref(OTHER))
    await h.use()

    async def boom(sid, account):
        raise RuntimeError("x")
    h.o.switch_account_manual = boom
    h.o._maybe_apply_browser_switch("s1", "done")
    await h.run_spawned()
    assert h.prompts[0][1] == switch_failed_prompt("beta", "failed")


@pytest.mark.asyncio
async def test_teardown_clears_the_pending_switch(isolated_db, monkeypatch):
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER), preferred=_pref(OTHER))
    await h.use()
    for attr in ("_last_prompt", "_turn_restart_at", "_self_model_state",
                 "_handled_model_requests", "_overlays", "_pending_initial_prompt"):
        setattr(h.o, attr, {})
    h.o._codex = h.o._x11 = h.o._native = None

    async def release_lease(sid):
        pass
    h.o._release_session_lease = release_lease
    assert h.o._pending_browser_switch == {"s1": "beta"}
    await h.o._teardown_driver_state("s1")
    assert h.o._pending_browser_switch == {}


def test_persist_status_drives_the_switch():
    """The status pump is what wires the consumer (the C1 lesson of the model request)."""
    import inspect
    src = inspect.getsource(orch_mod.SessionOrchestrator._persist_status)
    assert "self._maybe_apply_browser_switch(session_id, status)" in src


# --- A: a non-preferred cross-account browser needs the user's card ------------------------

@pytest.mark.asyncio
async def test_requested_non_preferred_browser_on_another_account_is_confirm_not_switch(
        isolated_db, monkeypatch):
    """Confused deputy: the session's deviceId is only its word for the user's choice."""
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER), preferred=_pref(MINE))
    out = await h.use("d-other")
    assert out["kind"] == "confirm" and out["account"] == "beta" and out["label"] == "Home PC"
    assert out["message"] == ('Call confirm_browser_switch with deviceId "d-other". The user '
                              "approves switching this session to account beta on a card.")
    assert h.o._pending_browser_switch == {}
    h.o._maybe_apply_browser_switch("s1", "done")
    assert h.spawned == []


@pytest.mark.asyncio
async def test_confirm_records_the_switch_and_audits_confirmed(isolated_db, monkeypatch):
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER), preferred=_pref(MINE))
    out = await h.confirm("d-other", "beta", "Home PC")
    assert out["kind"] == "switch" and "End your turn now" in out["message"]
    assert h.o._pending_browser_switch == {"s1": "beta"}
    [data] = await _audits()
    assert data["confirmed"] is True and data["switched"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("account,label", [("gamma", "Home PC"), ("beta", "Somebody else")])
async def test_confirm_with_a_card_that_misdescribes_the_target_records_nothing(
        isolated_db, monkeypatch, account, label):
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER))
    out = await h.confirm("d-other", account, label)
    assert out["kind"] == "confirm" and h.o._pending_browser_switch == {}
    [data] = await _audits()
    assert data["confirmed"] is False and data["switched"] is False


@pytest.mark.asyncio
async def test_confirm_re_resolves_a_target_that_became_blocked(isolated_db, monkeypatch):
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER), enabled=["alpha"])
    out = await h.confirm("d-other", "beta", "Home PC")
    assert out["kind"] == "ask" and h.o._pending_browser_switch == {}


@pytest.mark.asyncio
async def test_confirm_of_a_browser_that_left_the_bridge_asks(isolated_db, monkeypatch):
    h = _H(_rec(), monkeypatch, results=_results(MINE))
    out = await h.confirm("d-other", "beta", "Home PC")
    assert out["kind"] == "ask" and h.o._pending_browser_switch == {}


# --- B: the switch is re-checked right before it runs ----------------------------------------

@pytest.mark.asyncio
async def test_a_target_blocked_after_use_browser_is_not_switched(isolated_db, monkeypatch):
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER), preferred=_pref(OTHER))
    await h.use()
    h.o._account_is_dead = lambda account, model=None: account == "beta"
    h.o._maybe_apply_browser_switch("s1", "done")
    await h.run_spawned()
    assert h.switches == []
    assert [t for _, t, _ in h.prompts] == [
        switch_failed_prompt("beta", "account at its usage limit")]


@pytest.mark.asyncio
async def test_a_pin_change_drops_the_pending_switch(isolated_db, monkeypatch):
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER), preferred=_pref(OTHER))
    await h.use()

    async def persist_pin(sid, pinned):
        pass
    h.o._persist_pin = persist_pin
    await h.o.set_account_pin("s1", True)
    assert h.o._pending_browser_switch == {}


@pytest.mark.asyncio
async def test_another_manual_switch_drops_the_pending_switch(isolated_db, monkeypatch):
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER), preferred=_pref(OTHER))
    await h.use()
    del h.o.switch_account_manual          # back to the real method
    monkeypatch.setattr("viberpit.accounts.list_accounts",
                        lambda: [{"name": "alpha"}, {"name": "beta"}])

    async def reassign(rec, new, *, reason):
        return "unsupported"
    h.o._reassign = reassign
    await h.o.switch_account_manual("s1", "alpha")
    assert h.o._pending_browser_switch == {}


# --- C: deferral and shutdown ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_switch_deferred_by_a_card_lands_once_after_it_clears(isolated_db, monkeypatch):
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER), preferred=_pref(OTHER))
    await h.use()
    h.o._drivers["s1"].awaiting_user_input = True
    h.o._maybe_apply_browser_switch("s1", "waiting_input")
    assert h.spawned == []
    h.o._drivers["s1"].awaiting_user_input = False
    h.o._maybe_apply_browser_switch("s1", "in_progress")
    h.o._maybe_apply_browser_switch("s1", "done")
    h.o._maybe_apply_browser_switch("s1", "done")
    await h.run_spawned()
    assert h.switches == [("s1", "beta")] and len(h.prompts) == 1


@pytest.mark.asyncio
async def test_no_switch_during_shutdown(isolated_db, monkeypatch):
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER), preferred=_pref(OTHER))
    await h.use()
    h.o._shutting_down = True
    h.o._maybe_apply_browser_switch("s1", "done")
    assert h.spawned == []


@pytest.mark.asyncio
async def test_an_audit_failure_still_answers_and_keeps_state_consistent(isolated_db,
                                                                          monkeypatch):
    import server.audit as audit_mod

    async def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(audit_mod, "record_audit", boom)
    h = _H(_rec(), monkeypatch, results=_results(MINE, OTHER), preferred=_pref(OTHER))
    out = await h.use()
    assert out["kind"] == "switch" and h.o._pending_browser_switch == {"s1": "beta"}
