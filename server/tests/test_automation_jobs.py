"""The ladder classifies every moded engine; the guard must be able to fail."""
import pytest

from server.automations.jobs import LADDERS, Job, Rung, engines_of, jobs_in_order
from server.automations.oversight import AutomationOversight
from server.automations.registry import AutomationRegistry, registry


def test_every_moded_engine_has_a_ladder():
    assert {a.id for a in registry.all() if a.modes} == set(LADDERS)


def test_ladder_modes_equal_engine_modes():
    for automation_id, ladder in LADDERS.items():
        assert list(ladder.rungs) == list(registry.get(automation_id).modes), automation_id
        assert ladder.rungs['off'] is Rung.OFF


def test_recommended_is_a_known_mode():
    for automation_id, ladder in LADDERS.items():
        assert ladder.recommended in ladder.rungs, automation_id


def test_judgment_recommendations_capped():
    for automation_id in ('cicd-doctor', 'archive-audit', 'sdlc-intake', 'pm-triage',
                          'control-band-monitor'):
        ladder = LADDERS[automation_id]
        assert ladder.rungs[ladder.recommended] <= Rung.SUGGEST, automation_id
        assert ladder.held_back, automation_id


def test_spec_table_spot_checks():
    assert LADDERS['cicd-doctor'].rungs['propose'] is Rung.WATCH
    assert LADDERS['deploy-monitor'].rungs['file'] is Rung.WATCH
    assert LADDERS['gh-reconcile'].rungs['dry_run'] is Rung.WATCH
    assert LADDERS['error-triage'].rungs['file'] is Rung.WATCH
    assert LADDERS['pr-doctor'].recommended == 'auto'
    assert LADDERS['gh-reconcile'].recommended == 'apply'


def test_rung_labels_and_job_vocabulary():
    assert [r.label for r in Rung] == ['Off', 'Watch', 'Suggest', 'Act']
    assert [j.label for j in jobs_in_order()] == [
        'Keep work moving', 'Land PRs', 'Look after sessions',
        'Keep the board in sync', 'Plan ahead', 'Report problems']
    assert [j.id for j in jobs_in_order()] == [
        'work', 'prs', 'sessions', 'board', 'plan', 'problems']


def test_every_engine_belongs_to_exactly_one_job():
    grouped = [i for job in Job for i in engines_of(job)]
    assert sorted(grouped) == sorted(a.id for a in registry.all())
    assert engines_of(Job.REPORT_PROBLEMS) == ['error-triage', 'session-feedback']


def test_guard_can_fail():
    class Fake:
        id = 'fake-moded'
        modes = ('off', 'on')

    local = AutomationRegistry()
    local.register(Fake(),  # type: ignore[arg-type]
                    oversight=AutomationOversight(
        Job.PLAN_AHEAD, 'Nothing.', {'off': 'Off.', 'on': 'On.'}))
    with pytest.raises(ValueError, match='fake-moded'):
        local.validate_oversight(require_all=True)


# --- Derived job state (Task 3) -------------------------------------------------

from server.automations.jobs import (  # noqa: E402
    EngineRow, job_states, plan_job, stored_mode, target_mode)


def _rows(**modes: str) -> dict[str, EngineRow]:
    """Every laddered engine disabled, except the ones named (enabled at that mode)."""
    rows = {i: EngineRow(i, False, None) for i in LADDERS}
    for key, mode in modes.items():
        engine_id = key.replace('_', '-')
        rows[engine_id] = EngineRow(engine_id, True, mode)
    return rows


def _state(job: Job, rows):
    return next(s for s in job_states(rows) if s.job is job)


def test_enabled_null_mode_two_mode_engine_reads_active():
    assert stored_mode('backlog-runner', EngineRow('backlog-runner', True, None)) == 'on'


def test_null_mode_reads_the_declared_default_else_off_and_disabled_rows_read_off():
    # PR Doctor's loop runs a NULL row as ``propose``; gh-reconcile declares no
    # default, so its NULL row never reaches ``apply``.
    assert stored_mode('pr-doctor', EngineRow('pr-doctor', True, None)) == 'propose'
    assert stored_mode('gh-reconcile', EngineRow('gh-reconcile', True, None)) == 'off'
    assert stored_mode('pr-doctor', EngineRow('pr-doctor', False, 'auto')) == 'off'


def test_unknown_non_null_mode_reads_off_even_when_the_engine_declares_a_default():
    # The loop resolves only a NULL mode to the default; a bogus stored mode is off.
    assert stored_mode('pr-doctor', EngineRow('pr-doctor', True, 'bogus')) == 'off'
    assert stored_mode('needs-you-hygiene',
                       EngineRow('needs-you-hygiene', True, 'bogus')) == 'off'
    assert stored_mode('pr-doctor', EngineRow('pr-doctor', True, None)) == 'propose'


def test_retired_mode_maps_before_rung():
    assert stored_mode('archive-audit', EngineRow('archive-audit', True, 'act')) == 'propose'


def test_job_rung_is_max_and_custom_lists_divergence():
    state = _state(Job.LAND_PRS,
                   _rows(pr_doctor='auto', cicd_doctor='correct', deploy_monitor='file'))
    assert state.rung is Rung.ACT
    assert state.custom == ['cicd-doctor']
    assert state.held_back == []

    state = _state(Job.LAND_PRS,
                   _rows(pr_doctor='auto', cicd_doctor='propose', deploy_monitor='file'))
    assert state.custom == []
    assert state.held_back == ['CI auto-repair waits for you']


def test_target_mode_caps_judgment_at_recommendation():
    assert target_mode('cicd-doctor', Rung.ACT) == 'propose'
    assert target_mode('deploy-monitor', Rung.WATCH) == 'file'
    assert target_mode('error-triage', Rung.SUGGEST) == 'file'
    assert target_mode('pr-doctor', Rung.WATCH) == 'off'


def test_target_mode_selects_by_rung_not_list_position():
    # pr-doctor's modes are off, auto, propose: Suggest must pick propose, not "the
    # last mode before auto".
    assert target_mode('pr-doctor', Rung.SUGGEST) == 'propose'
    assert target_mode('pr-doctor', Rung.ACT) == 'auto'


def test_plan_job_off_disables():
    rows = _rows(pr_doctor='auto', cicd_doctor='correct', deploy_monitor='file')
    changes = plan_job(Job.LAND_PRS, Rung.OFF, rows)
    assert {c.id for c in changes} == set(engines_of(Job.LAND_PRS))
    assert all(c.after_mode == 'off' and c.after_enabled is False for c in changes)


def test_plan_job_lists_only_engines_that_change():
    rows = _rows(pr_doctor='auto')
    changes = {c.id: c for c in plan_job(Job.LAND_PRS, Rung.ACT, rows)}
    assert set(changes) == {'cicd-doctor', 'deploy-monitor'}
    assert changes['cicd-doctor'].before_mode == 'off'
    assert changes['cicd-doctor'].after_mode == 'propose'
    assert changes['cicd-doctor'].after_enabled is True


def test_plan_recommended_moves_every_engine_to_its_recommendation():
    from server.automations.jobs import plan_recommended

    rows = _rows(pr_doctor='propose')
    changes = {c.id: c for c in plan_recommended(rows)}
    assert changes['pr-doctor'].after_mode == 'auto'
    assert set(changes) == set(LADDERS)
    assert all(c.after_enabled for c in changes.values())
    rows = {c.id: EngineRow(c.id, True, c.after_mode) for c in changes.values()}
    assert plan_recommended(rows) == []


def test_report_problems_available_is_off_watch():
    assert _state(Job.REPORT_PROBLEMS, _rows()).available == [Rung.OFF, Rung.WATCH]


def test_operator_triggered_engines_excluded():
    ids = {e.id for s in job_states(_rows()) for e in s.engines}
    assert not ids & {'pm-onboard', 'pm-onboard-constitution', 'pm-classify'}
    assert ids == set(LADDERS)


def test_job_states_are_in_job_order_and_all_off_reads_off():
    states = job_states(_rows())
    assert [s.job for s in states] == jobs_in_order()
    assert all(s.rung is Rung.OFF and s.custom == [] and s.held_back == [] for s in states)


def test_essentials_at_most_three():
    from server.automations.product_policy import PRODUCT_POLICY_SCHEMA
    schemas = {a.id: a.config_schema for a in registry.all()}
    schemas["product-policy"] = PRODUCT_POLICY_SCHEMA
    for sid, schema in schemas.items():
        n = sum(1 for f in schema if f.essential)
        assert n <= 3, f"{sid} has {n} essential fields"
    assert any(f.essential for s in schemas.values() for f in s)


def test_essential_flag_serialized():
    from server.automations.base import ConfigField
    assert ConfigField("k", "K", "int", 1).to_dict()["essential"] is False
    assert ConfigField("k", "K", "int", 1, essential=True).to_dict()["essential"] is True


def test_no_essential_field_is_deprecated():
    for a in registry.all():
        for f in a.config_schema:
            if f.essential:
                assert not f.deprecated, f"{a.id}.{f.key}"


# --- NULL-mode resolution: one declaration, read by the loops and the dial ---------

def _bare_orch():
    import server.sessions.orchestrator as orch_mod
    orch = orch_mod.SessionOrchestrator.__new__(orch_mod.SessionOrchestrator)
    orch._draining = False
    return orch


async def _pr_doctor_mode(orch) -> str:
    # PR Doctor's loop gates on ``enabled`` and reads its mode through this seam.
    return await orch._pr_autofix_mode()


async def _runner_mode(_orch) -> str:
    from server.automations.runner_config import read_runner_config
    return (await read_runner_config(apply_plan=False))[0]


async def _milestones_mode(_orch) -> str:
    from server.automations.milestones_refresh import read_config
    return (await read_config())[0]


async def _synth_mode(_orch) -> str:
    from server.automations.sdlc_synthesizer import read_synth_mode
    return (await read_synth_mode())[0]


def _seam(name: str):
    async def read(orch) -> str:
        return (await getattr(orch, name)())[0]
    return read


#: Each engine's loop-side mode reader — what the loop itself would run in.
LOOP_MODE_READERS = {
    'backlog-runner': _runner_mode,
    'capacity-governor': _seam('_capacity_governor_read_config'),
    'decision-escalation': _seam('_decision_escalation_read_config'),
    'pr-doctor': _pr_doctor_mode,
    'cicd-doctor': _seam('_cicd_read_config'),
    'deploy-monitor': _seam('_deploy_monitor_read_config'),
    'autopilot': _seam('_autopilot_read_config'),
    'archive-audit': _seam('_archaudit_read_config'),
    'pm-sync': _seam('_pm_sync_read_config'),
    'gh-reconcile': _seam('_gh_reconcile_read_config'),
    'needs-you-hygiene': _seam('_needs_you_hygiene_read_config'),
    'milestones-refresh': _milestones_mode,
    'pm-triage': _seam('_pm_triage_read_config'),
    'sdlc-intake': _seam('_sdlc_intake_read_config'),
    'sdlc-synthesizer': _synth_mode,
    'control-band-monitor': _seam('_control_band_read_config'),
    'error-triage': _seam('_error_triage_read_config'),
    'session-feedback': _seam('_session_feedback_read_config'),
}


def test_every_laddered_engine_has_a_loop_reader():
    assert set(LOOP_MODE_READERS) == set(LADDERS)


@pytest.mark.parametrize('automation_id', sorted(LADDERS))
@pytest.mark.parametrize('mode', [None, 'nonsense'])
def test_stored_mode_of_an_enabled_row_reads_what_its_loop_runs(
        automation_id, mode, isolated_db):
    import asyncio

    from sqlalchemy import update

    from server.db import db_session
    from server.db.models import Automation

    async def run() -> str:
        await registry.ensure_rows()
        async with db_session() as db:
            await db.execute(update(Automation).where(Automation.id == automation_id)
                             .values(enabled=True, mode=mode))
        return await LOOP_MODE_READERS[automation_id](_bare_orch())

    loop_mode = asyncio.run(run())
    assert stored_mode(automation_id, EngineRow(automation_id, True, mode)) == loop_mode


def test_default_mode_must_be_an_active_mode():
    class Fake:
        id = 'fake-default'
        modes = ('off', 'on')
        default_mode = 'off'

    local = AutomationRegistry()
    local.register(Fake(),  # type: ignore[arg-type]
                   oversight=AutomationOversight(
                       Job.PLAN_AHEAD, 'Nothing.', {'off': 'Off.', 'on': 'On.'}))
    with pytest.raises(ValueError, match="fake-default.*default mode"):
        local.validate_oversight()


def test_synthesizer_legacy_modes_read_as_on():
    from server.automations.base import retired_modes_of
    assert retired_modes_of(registry.get('sdlc-synthesizer')) == {'propose': 'on', 'auto': 'on'}
    for legacy in ('propose', 'auto'):
        assert stored_mode('sdlc-synthesizer',
                           EngineRow('sdlc-synthesizer', True, legacy)) == 'on'


# --- Every rung a dial offers reads back after the dial writes it (T3 guard) -------

def _apply(rows: dict[str, EngineRow], changes) -> dict[str, EngineRow]:
    out = dict(rows)
    for c in changes:
        out[c.id] = EngineRow(c.id, c.after_enabled, c.after_mode)
    return out


def _all_recommended() -> dict[str, EngineRow]:
    return {i: EngineRow(i, True, ladder.recommended) for i, ladder in LADDERS.items()}


@pytest.mark.parametrize('start', ['all_off', 'all_recommended'])
@pytest.mark.parametrize('job', list(Job), ids=lambda j: j.id)
def test_every_available_rung_reads_back_after_plan_job(job, start):
    base = _rows() if start == 'all_off' else _all_recommended()
    for rung in _state(job, base).available:
        after = _apply(base, plan_job(job, rung, base))
        assert _state(job, after).rung is rung, (job.id, rung.label)


def test_job_membership_is_declared_once_on_the_oversight():
    from dataclasses import fields

    from server.automations.jobs import Ladder
    assert 'job' not in {f.name for f in fields(Ladder)}


# --- Risk-tolerance caveats on the held-back line (final review item 2) ------------

from server.automations.jobs import (  # noqa: E402
    CAUTIOUS_BOARD, CAUTIOUS_PLAN, policy_caveats)


def _policy(**over) -> dict:
    from server.automations.product_policy import effective_policy
    return effective_policy(over)


def test_hygiene_on_and_a_cautious_product_adds_the_board_caveat():
    rows = _rows(needs_you_hygiene='on')
    assert policy_caveats(rows, [_policy(risk_tolerance='cautious')],
                          autoresolve_enabled=True) == {Job.BOARD_IN_SYNC: [CAUTIOUS_BOARD]}
    assert CAUTIOUS_BOARD == 'cautious products: board tidying is recommended, not applied'


def test_no_board_caveat_when_hygiene_is_not_on_for_the_cautious_product():
    cautious = _policy(risk_tolerance='cautious')
    assert policy_caveats(_rows(needs_you_hygiene='dry_run'), [cautious],
                          autoresolve_enabled=True) == {}
    # The product's own needs_you_automation lowers hygiene's effective mode.
    assert policy_caveats(_rows(needs_you_hygiene='on'),
                          [_policy(risk_tolerance='cautious', needs_you_automation='dry_run')],
                          autoresolve_enabled=True) == {}
    assert policy_caveats(_rows(needs_you_hygiene='on'), [_policy(risk_tolerance='bold')],
                          autoresolve_enabled=True) == {}
    assert policy_caveats(_rows(needs_you_hygiene='on'), [], autoresolve_enabled=True) == {}


def test_synthesizer_on_and_a_cautious_product_adds_the_plan_caveat():
    rows = _rows(sdlc_synthesizer='on')
    assert policy_caveats(rows, [_policy(risk_tolerance='balanced'),
                                 _policy(risk_tolerance='cautious')],
                          autoresolve_enabled=True) == {Job.PLAN_AHEAD: [CAUTIOUS_PLAN]}
    assert CAUTIOUS_PLAN == 'cautious products: every spec and plan gate waits for you'
    assert policy_caveats(rows, [_policy(risk_tolerance='balanced')],
                          autoresolve_enabled=True) == {}
    # With the gate kill switch off every product acts as cautious.
    assert policy_caveats(rows, [_policy(risk_tolerance='bold')],
                          autoresolve_enabled=False) == {Job.PLAN_AHEAD: [CAUTIOUS_PLAN]}
    assert policy_caveats(_rows(), [_policy(risk_tolerance='cautious')],
                          autoresolve_enabled=True) == {}


def test_e2e_jobs_fixture_matches_server_output():
    """``web/e2e/fixtures/jobs.ts`` is a pasted snapshot of ``GET /automations/jobs``
    for a fresh install; it must not drift from the ladders (#3758)."""
    import json
    from pathlib import Path

    src = (Path(__file__).resolve().parents[2] / "web/e2e/fixtures/jobs.ts").read_text()
    fixture = json.loads(src[src.index("[\n"):src.rindex("]") + 1].replace(",\n]", "\n]")
                         .replace(",\n  ]", "\n  ]").replace(",\n    ]", "\n    ]"))
    rows = {i: EngineRow(i, True, lad.recommended) for i, lad in LADDERS.items()}
    expected = [{
        "id": s.job.id, "label": s.job.label, "promise": s.job.promise,
        "rung": s.rung.label, "available": [r.label for r in s.available],
        "custom": s.custom, "heldBack": s.held_back,
        "engines": [{
            "id": e.id, "name": e.name, "mode": e.mode, "rung": e.rung.label,
            "recommendedMode": e.recommended_mode,
            "recommendedRung": e.recommended_rung.label, "custom": e.custom,
            "rungs": {m: r.label for m, r in LADDERS[e.id].rungs.items()},
        } for e in s.engines],
    } for s in job_states(rows)]
    stripped = [{k: v for k, v in j.items() if k not in ("lastAction", "needsYou", "autoDispatchProducts")}
                for j in fixture]
    assert stripped == expected
