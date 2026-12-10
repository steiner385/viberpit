"""Unit tests for the open-stage classifier (server/pipeline/stage.py)."""
from datetime import datetime, timezone, timedelta

from server.pipeline.stage import (
    derive_merged_stage, derive_open_stage, derive_queue_stage, is_required_ci_red,
    superseded_failures)


def test_draft_is_parked():
    assert derive_open_stage("passing", None, is_draft=True) == "parked"


def test_draft_is_parked_regardless_of_checks():
    assert derive_open_stage("pending", "CLEAN", is_draft=True) == "parked"


def test_failing_checks_is_parked():
    assert derive_open_stage("failing", None, is_draft=False) == "parked"


def test_pending_checks_is_ci():
    assert derive_open_stage("pending", None, is_draft=False) == "ci"


def test_pending_checks_clean_is_ci():
    assert derive_open_stage("pending", "CLEAN", is_draft=False) == "ci"


def test_passing_dirty_is_parked():
    assert derive_open_stage("passing", "DIRTY", is_draft=False) == "parked"


def test_passing_clean_is_ready():
    assert derive_open_stage("passing", "CLEAN", is_draft=False) == "ready"


def test_none_checks_clean_is_ready():
    assert derive_open_stage("none", None, is_draft=False) == "ready"


def test_none_checks_dirty_is_parked():
    assert derive_open_stage("none", "DIRTY", is_draft=False) == "parked"


def test_passing_no_merge_state_is_ready():
    # None merge_state_status (e.g. API not yet returned) → ready (not DIRTY)
    assert derive_open_stage("passing", None, is_draft=False) == "ready"


# --- Merged stage ---

_NOW = datetime(2026, 6, 24, 12, 0, 0, tzinfo=timezone.utc)


def test_merged_within_retention_returns_merged():
    merged_at = (_NOW - timedelta(days=2)).isoformat()
    assert derive_merged_stage(merged_at, _NOW) == "merged"


def test_merged_older_than_retention_returns_none():
    merged_at = (_NOW - timedelta(days=8)).isoformat()
    assert derive_merged_stage(merged_at, _NOW) is None


def test_merged_none_merged_at_returns_none():
    assert derive_merged_stage(None, _NOW) is None


def test_merged_with_trailing_z_parses():
    merged_at = "2026-06-23T10:00:00Z"
    assert derive_merged_stage(merged_at, _NOW) == "merged"


def test_merged_has_deploy_returns_none():
    # has_deploy=True: deploy stages not implemented (TODO slice 1d)
    merged_at = (_NOW - timedelta(days=1)).isoformat()
    assert derive_merged_stage(merged_at, _NOW, has_deploy=True) is None


def test_merged_exactly_at_retention_boundary():
    # age == retention_days: still on board (> not >=)
    merged_at = (_NOW - timedelta(days=7)).isoformat()
    assert derive_merged_stage(merged_at, _NOW) == "merged"


# --- Queue stage (slice 1b — unit-tested; not live-parity-gated on a no-merge-queue repo) ---

def test_queue_unmergeable_dirty_is_unmergeable():
    # The PR's own base conflict (DIRTY) → genuine 'unmergeable'.
    assert derive_queue_stage(queue_state="UNMERGEABLE", merge_state_status="DIRTY") == (
        "queue", "unmergeable",
    )


def test_queue_unmergeable_nondirty_is_queue_blocked():
    # UNMERGEABLE but not DIRTY = cascade victim poisoned by a conflicting entry ahead.
    assert derive_queue_stage(queue_state="UNMERGEABLE", merge_state_status="BLOCKED") == (
        "queue", "queue-blocked",
    )


def test_queue_unmergeable_flag_without_entry_state():
    # The queueProgress 'unmergeable' signal alone suffices (refreshes on a different cadence).
    assert derive_queue_stage(unmergeable=True, merge_state_status="UNKNOWN") == (
        "queue", "queue-blocked",
    )


def test_queue_group_failed():
    assert derive_queue_stage(group_failed=True) == ("queue", "group-failed")


def test_queue_progressing_has_no_substate():
    assert derive_queue_stage() == ("queue", None)


def test_queue_unmergeable_precedence_over_group_failed():
    # Ejection risk takes precedence over a group-build failure substate.
    assert derive_queue_stage(
        queue_state="UNMERGEABLE", merge_state_status="DIRTY", group_failed=True
    ) == ("queue", "unmergeable")


def test_red_only_on_a_non_required_check_is_ready_not_parked():
    """#3039: UNSTABLE = every required check passed and the branch is mergeable, so a
    PR whose rollup is red only from an advisory check is not parked on the board."""
    assert derive_open_stage("failing", "UNSTABLE", is_draft=False) == "ready"
    assert derive_open_stage("failing", "BLOCKED", is_draft=False) == "parked"


def test_is_required_ci_red_reads_the_merge_state_and_fails_safe():
    assert is_required_ci_red("failing", "BLOCKED")
    assert is_required_ci_red("failing", None)      # unknown -> the rollup's word
    assert is_required_ci_red("failing", "")
    assert not is_required_ci_red("failing", "UNSTABLE")
    for checks in ("passing", "pending", "none"):
        assert not is_required_ci_red(checks, "BLOCKED"), checks


def test_queued_pr_with_advisory_red_is_not_parked():
    # #3494: queued PRs report mergeStateStatus UNKNOWN (no UNSTABLE), yet GitHub only
    # enqueues once required checks pass — a red rollup there is advisory.
    assert derive_open_stage("failing", "UNKNOWN", False, in_merge_queue=True) == "ready"
    assert derive_open_stage("failing", "UNKNOWN", False) == "parked"


def test_queue_does_not_excuse_a_draft():
    assert derive_open_stage("failing", "UNKNOWN", True, in_merge_queue=True) == "parked"


# --- superseded_failures (KinDash#22707) -----------------------------------------

def _cd(name, conclusion, *, started=None, completed=None, run=1, attempt=2):
    from server.github.pr_status import CheckDetail
    return CheckDetail(name=name, conclusion=conclusion, started_at=started,
                       completed_at=completed, run_id=run, run_attempt=attempt)


def test_failure_superseded_by_a_later_running_check_of_the_same_rerun_attempt():
    checks = [_cd("ci", "failure", completed="2026-12-10T17:11:43Z"),
              _cd("tests", "pending", started="2026-12-10T17:21:14Z")]
    assert superseded_failures(checks) == frozenset({"ci"})


def test_attempt_one_is_never_a_rerun():
    """Attempt 1 carrying on after an early red (a later job starts) is the same
    attempt — the red is final."""
    checks = [_cd("lint", "failure", completed="2026-12-10T16:32:00Z", attempt=1),
              _cd("integration", "pending", started="2026-12-10T16:33:00Z", attempt=1)]
    assert superseded_failures(checks) == frozenset()


def test_a_different_runs_rerun_does_not_supersede():
    checks = [_cd("ci", "failure", completed="2026-12-10T17:11:43Z", run=1),
              _cd("tests", "pending", started="2026-12-10T17:21:14Z", run=2)]
    assert superseded_failures(checks) == frozenset()


def test_a_red_from_the_rerun_attempt_itself_is_not_superseded():
    """The re-run's own job failed while a sibling it started alongside still runs:
    that red is the retry's verdict, not one being replaced."""
    checks = [_cd("shard-1", "failure", completed="2026-12-10T17:30:00Z"),
              _cd("shard-2", "pending", started="2026-12-10T17:21:14Z")]
    assert superseded_failures(checks) == frozenset()
