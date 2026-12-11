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
