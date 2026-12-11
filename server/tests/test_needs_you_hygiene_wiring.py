"""Needs-you hygiene is registered, primary-only, torn down, and reports status."""
from __future__ import annotations

import asyncio
import inspect


def test_needs_you_hygiene_is_registered_with_oversight():
    from server.automations.registry import registry
    a = registry.get("needs-you-hygiene")
    assert a.modes == ("off", "dry_run", "on") and a.work_class == "maintenance"
    oversight = registry.oversight_for("needs-you-hygiene")
    assert oversight is not None
    assert {r.target_id for r in oversight.relationships} >= {"gh-reconcile", "backlog-runner"}


def test_needs_you_hygiene_loop_is_primary_only_and_torn_down():
    from server.sessions import orchestrator as mod
    assert "_needs_you_hygiene_task" in mod._PRIMARY_ONLY_LOOP_ATTRS
    assert '"_needs_you_hygiene_task"' in inspect.getsource(mod.SessionOrchestrator.stop)
    assert "needs-you-hygiene-loop" in inspect.getsource(mod.SessionOrchestrator.start)
    statuses_src = inspect.getsource(mod.SessionOrchestrator.automation_statuses)
    assert '"needs-you-hygiene": getattr(self, "_needs_you_hygiene_ctx", None)' in statuses_src


def test_read_config_resolves_an_enabled_row_without_mode_to_on(monkeypatch):
    from server.automations import config_store
    from server.sessions.orchestrator import SessionOrchestrator
    seen: dict = {}

    async def fake_read(automation, *, modes, default_mode=None, log_key=None):
        seen.update(modes=modes, default_mode=default_mode)
        return default_mode, {}

    monkeypatch.setattr(config_store, "read_automation_config", fake_read)
    orch = SessionOrchestrator.__new__(SessionOrchestrator)
    mode, _ = asyncio.run(SessionOrchestrator._needs_you_hygiene_read_config(orch))
    assert mode == "on" and seen["modes"] == ("dry_run", "on")


def test_the_loop_applies_through_the_orchestrators_issue_seams():
    """The executor reaches the orchestrator's OWN issue writers under the facade's
    public names, so the loop and ``POST /api/pm/recommendations/apply`` (which hands
    it ``app.state.sessions``) run the same code."""
    from server.sessions.facade import InProcessOrchestratorAdapter
    from server.sessions.orchestrator import SessionOrchestrator
    from server.sessions.remote import RemoteOrchestrator
    orch = SessionOrchestrator.__new__(SessionOrchestrator)
    seams = SessionOrchestrator._hygiene_seams(orch)
    for name in ("pm_issue_close", "pm_board_status", "pm_remove_dependency"):
        assert getattr(seams, name).__func__ is getattr(SessionOrchestrator, f"_{name}")
        assert hasattr(InProcessOrchestratorAdapter, name)
        assert hasattr(RemoteOrchestrator, name)


def test_the_loop_assesses_close_outs_through_the_orchestrators_gh_seam(monkeypatch):
    """Design §3: the loop's assessor is the orchestrator's, which hands the
    assessor its own ``gh_run`` seam and context, with the engine-safe helper
    identity — so tests (and the runner's fakes) govern every GitHub read."""
    from server.automations import closeout_assessor
    from server.sessions import helper_call
    from server.sessions import orchestrator as mod
    assert "assess=self._needs_you_hygiene_assess" in inspect.getsource(
        mod.SessionOrchestrator.__init__)
    seen: dict = {}

    async def fake(ctx, row, *, gh_run, _config_dir=None, _query_fn=None):
        seen.update(ctx=ctx, row=row, gh_run=gh_run, cfg=_config_dir)
        return {"decision": None}
    monkeypatch.setattr(closeout_assessor, "assess_and_record", fake)
    monkeypatch.setattr(helper_call, "pick_helper_config_dir", lambda: "/cfg/helper")
    orch = mod.SessionOrchestrator.__new__(mod.SessionOrchestrator)
    orch._gh_run = gh = object()
    orch._needs_you_hygiene_ctx = ctx = object()
    assert asyncio.run(mod.SessionOrchestrator._needs_you_hygiene_assess(orch, "row")) == {
        "decision": None}
    assert seen == {"ctx": ctx, "row": "row", "gh_run": gh, "cfg": "/cfg/helper"}


def test_the_loop_reviews_parked_issues_through_the_orchestrators_gh_seam(monkeypatch):
    """Design §4: the parked reviewer gets the orchestrator's ``gh_run`` and context
    with the engine-safe helper identity; a run's state lands under its own target."""
    from server.automations import parked_reviewer
    from server.sessions import helper_call
    from server.sessions import orchestrator as mod
    src = inspect.getsource(mod.SessionOrchestrator.__init__)
    assert "review_parked=self._needs_you_hygiene_review_parked" in src
    assert "owner_digest = self._owner_digest_seams()" in src
    assert "digest=owner_digest," in src and "owner_digest=owner_digest)" in src
    seen: dict = {}

    async def fake(ctx, row, *, gh_run, _config_dir=None, _query_fn=None):
        seen.update(ctx=ctx, row=row, gh_run=gh_run, cfg=_config_dir)
        return {"verdict": None}
    monkeypatch.setattr(parked_reviewer, "review_and_record", fake)
    monkeypatch.setattr(helper_call, "pick_helper_config_dir", lambda: "/cfg/helper")
    orch = mod.SessionOrchestrator.__new__(mod.SessionOrchestrator)
    orch._gh_run = gh = object()
    runs: list = []

    class _Ctx:
        async def set_target_state(self, target, state):
            runs.append((target, state))
    orch._needs_you_hygiene_ctx = ctx = _Ctx()
    assert asyncio.run(mod.SessionOrchestrator._needs_you_hygiene_review_parked(
        orch, "row")) == {"verdict": None}
    assert seen == {"ctx": ctx, "row": "row", "gh_run": gh, "cfg": "/cfg/helper"}
    asyncio.run(mod.SessionOrchestrator._needs_you_hygiene_record_parked_run(
        orch, "p", {"pending": []}))
    assert runs == [("parked-review:p", {"pending": []})]


def test_the_digest_push_reuses_the_decision_needed_notify_path():
    """Design §5: one push class (``decision_needed``) for both digests, through one
    orchestrator helper — no second notify surface."""
    from server.sessions import orchestrator as mod
    src = inspect.getsource(mod.SessionOrchestrator._pm_decision_needed_notify)
    assert 'notify_event("decision_needed"' in src
    for name in ("_owner_digest_notify", "_decision_escalation_notify"):
        assert "_pm_decision_needed_notify" in inspect.getsource(
            getattr(mod.SessionOrchestrator, name))
    orch = mod.SessionOrchestrator.__new__(mod.SessionOrchestrator)
    seams = mod.SessionOrchestrator._owner_digest_seams(orch)
    for name in ("in_quiet_hours", "load", "last_sent", "notify", "record_sent",
                 "escalation_lines"):
        assert callable(getattr(seams, name))
    assert isinstance(seams.lock, asyncio.Lock)


def test_escalation_lines_are_computed_live_and_only_while_escalation_is_on():
    """Spec §9.1: a fresh orchestrator (no escalation tick yet, as after a restart)
    still answers the line, from escalation's read model; escalation off -> none."""
    from server.pm.escalation import ProductEscalation
    from server.sessions import orchestrator as mod
    from server.tests.test_decision_escalation_policy import _item
    orch = mod.SessionOrchestrator.__new__(mod.SessionOrchestrator)
    esc = ProductEscalation(slug="p", dispatchable=0, skipped={}, held=(_item("o/p#1"),),
                            starving=True, oldest_hold_hours=None)
    seen: list = []

    async def load(config):
        seen.append(config)
        return [esc]
    orch._decision_escalation_load = load  # type: ignore[attr-defined]
    for mode, want in (("notify", {"p": "1 held (1 decision), 0 dispatchable — why: starving"}),
                       ("off", {})):
        async def read(mode=mode):
            return mode, {"hold_age_hours": 48}
        orch._decision_escalation_read_config = read  # type: ignore[attr-defined]
        assert asyncio.run(mod.SessionOrchestrator._owner_digest_escalation_lines(orch)) == want
    assert seen == [{"hold_age_hours": 48}], "off reads nothing"
