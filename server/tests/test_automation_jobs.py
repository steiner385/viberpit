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


def test_null_mode_on_a_multi_mode_engine_and_disabled_rows_read_off():
    assert stored_mode('pr-doctor', EngineRow('pr-doctor', True, None)) == 'off'
    assert stored_mode('pr-doctor', EngineRow('pr-doctor', False, 'auto')) == 'off'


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


def test_essentials_are_visible_editable_fields():
    for a in registry.all():
        for f in a.config_schema:
            if f.essential:
                assert not f.deprecated, f"{a.id}.{f.key}"
