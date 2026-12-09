"""Pure PR Doctor engine: classify + plan_recovery + state machine."""
from __future__ import annotations

from server.github.pr_status import CheckDetail, PullRequestInfo
from server.automations import pr_doctor_engine as engine
from server.automations.pr_doctor_engine import ci_red_is_unproven, classify


def _pr(**kw) -> PullRequestInfo:
    base = dict(number=1, url="u", state="open", checks="passing", title="t",
                mergeable="MERGEABLE", merge_state_status="CLEAN")
    base.update(kw)
    return PullRequestInfo(**base)  # type: ignore[arg-type]  # **dict into a typed ctor


def test_classify_terminal_and_draft_are_none():
    assert classify(_pr(state="merged")) is None
    assert classify(_pr(state="closed")) is None
    assert classify(_pr(merge_state_status="DRAFT")) is None
    assert classify(_pr(is_draft=True)) is None


def test_classify_blocked_is_review():
    assert classify(_pr(merge_state_status="BLOCKED")) == "blocked"


def test_classify_blocked_with_failing_required_check_is_failing_ci():
    # GitHub reports merge_state_status=BLOCKED for a failing *required* check
    # (branch protection), not only for a review/approval gate. A failing check
    # is fixable, so it must classify as failing_ci — otherwise PR Doctor only
    # ever notifies and never fixes branch-protected PRs (the common case).
    assert classify(_pr(merge_state_status="BLOCKED", checks="failing")) == "failing_ci"
    # BLOCKED with non-failing checks and no auto-merge is a genuine review/approval gate → notify.
    assert classify(_pr(merge_state_status="BLOCKED", checks="passing")) == "blocked"


def test_classify_stuck_enqueue():
    # Armed + BLOCKED + not in queue = GitHub refused to enqueue (stuck-enqueue):
    # a mechanical failure, not a human review gate.
    assert classify(_pr(merge_state_status="BLOCKED", checks="passing",
                        auto_merge_enabled=True, in_merge_queue=False)) == "stuck_enqueue"
    # Armed + in queue already = not stuck.
    assert classify(_pr(merge_state_status="BLOCKED", checks="passing",
                        auto_merge_enabled=True, in_merge_queue=True)) == "blocked"
    # Not armed + BLOCKED = still a review gate.
    assert classify(_pr(merge_state_status="BLOCKED", checks="passing",
                        auto_merge_enabled=False, in_merge_queue=False)) == "blocked"


def test_classify_defers_stuck_enqueue_while_ci_is_still_in_flight():
    # #2324: this repo has no real GitHub merge queue, so `in_merge_queue` is
    # never true — a PR that just opened with auto-merge armed reads BLOCKED
    # + armed + not-in-queue for the first several minutes purely because its
    # checks haven't all reported yet, identical to a genuinely silently-
    # refused enqueue. A still-running check must defer, not fire.
    # Falls through to "blocked" (Notify, no action) rather than "stuck_enqueue"
    # (Mechanical) — "blocked" does not gate Backlog Runner capacity for the
    # product, and the next poll re-classifies once checks finish reporting.
    still_running = _detail(("changes", "success"), ("server-tests (4)", "pending"))
    assert classify(_pr(merge_state_status="BLOCKED", checks="pending",
                        auto_merge_enabled=True, in_merge_queue=False,
                        checks_detail=still_running)) == "blocked"


def test_classify_stuck_enqueue_once_checks_genuinely_resolve():
    # Once every check has actually reported (no pending/cancelled left) and
    # the PR is still BLOCKED + armed + not in queue, that is the real
    # stuck-enqueue signature — the guard must not blunt it.
    resolved = _detail(("changes", "success"), ("server-tests (4)", "success"))
    assert classify(_pr(merge_state_status="BLOCKED", checks="passing",
                        auto_merge_enabled=True, in_merge_queue=False,
                        checks_detail=resolved)) == "stuck_enqueue"


def test_classify_conflict_via_mergeable_or_dirty():
    assert classify(_pr(mergeable="CONFLICTING")) == "merge_conflict"
    assert classify(_pr(merge_state_status="DIRTY")) == "merge_conflict"
    # UNKNOWN mergeable with no DIRTY → not a conflict yet
    assert classify(_pr(mergeable="UNKNOWN")) is None


def test_classify_dirty_conflict_even_when_mergeable_unknown():
    assert classify(_pr(mergeable="UNKNOWN", merge_state_status="DIRTY")) == "merge_conflict"


def test_classify_out_of_date():
    assert classify(_pr(merge_state_status="BEHIND")) == "out_of_date"


def test_classify_conflict_beats_failing_ci():
    assert classify(_pr(checks="failing", mergeable="CONFLICTING")) == "merge_conflict"


def test_classify_failing_required_ci():
    assert classify(_pr(checks="failing", merge_state_status="CLEAN")) == "failing_ci"


def test_classify_unstable_nonrequired_is_not_failing_ci():
    # UNSTABLE = mergeable, only a non-required check is red → no session fix
    assert classify(_pr(checks="failing", merge_state_status="UNSTABLE")) is None


def test_classify_healthy_is_none():
    assert classify(_pr(checks="passing", merge_state_status="CLEAN")) is None


# ---------------------------------------------------------------------------
# #2218: a red that no check-run actually earned is not failing_ci
# ---------------------------------------------------------------------------

def _detail(*pairs) -> tuple[CheckDetail, ...]:
    return tuple(CheckDetail(name=n, conclusion=c) for n, c in pairs)


# The literal rollup of PR #2213's superseded sha 42b60b37 at 18:11:43Z, the
# minute PR Doctor dispatched a failing_ci recovery session against it:
# `cancel-in-progress` killed every substantive job and the `if: always()`
# aggregator turned that into one hard `failure` on a required context.
_SUPERSEDED_SHA_CHECKS = _detail(
    ("amendment", "success"), ("changes", "success"),
    ("e2e", "skipped"), ("frontend", "success"), ("lighthouse", "skipped"),
    ("lint-and-test-core", "cancelled"),
    ("server-tests (1)", "cancelled"), ("server-tests (2)", "cancelled"),
    ("server-tests (3)", "cancelled"), ("server-tests (4)", "cancelled"),
    ("lint-and-test", "failure"),
)


def test_classify_superseded_sha_is_not_failing_ci():
    # BLOCKED (the required `lint-and-test` is red) + checks=failing is exactly
    # what used to classify failing_ci and burn a dispatched session.
    assert classify(_pr(merge_state_status="BLOCKED", checks="failing",
                        checks_detail=_SUPERSEDED_SHA_CHECKS)) is None
    # Same shape on a branch GitHub still calls CLEAN (the rollup counts
    # CANCELLED as FAILURE on its own).
    assert classify(_pr(merge_state_status="CLEAN", checks="failing",
                        checks_detail=_SUPERSEDED_SHA_CHECKS)) is None


def test_classify_superseded_sha_does_not_fall_through_to_stuck_enqueue():
    # PR #2213 had auto-merge armed and no merge queue, so a plain `return None`
    # for the failing_ci arm is not enough: dropping through the BLOCKED branch
    # would classify stuck_enqueue and mechanically push an update-branch onto a
    # PR whose CI was never broken.
    assert classify(_pr(merge_state_status="BLOCKED", checks="failing",
                        auto_merge_enabled=True, in_merge_queue=False,
                        checks_detail=_SUPERSEDED_SHA_CHECKS)) is None


def test_classify_real_failure_with_pending_shard_is_failing_ci():
    # A null CheckRun conclusion parses as "pending" — the run has not reported.
    # A real (non-rollup) failure is evidence regardless (spec section 7).
    still_running = _detail(("lint-and-test-core", "failure"),
                            ("server-tests (4)", "pending"))
    assert classify(_pr(merge_state_status="BLOCKED", checks="failing",
                        checks_detail=still_running)) == "failing_ci"


def test_classify_rollup_failure_with_pending_input_stays_deferred():
    still_running = _detail(("lint-and-test", "failure"),
                            ("server-tests (4)", "pending"))
    assert classify(_pr(merge_state_status="BLOCKED", checks="failing",
                        checks_detail=still_running)) is None


def test_classify_completed_red_is_still_failing_ci():
    # The guard must not blunt the normal case: every check reported, one of
    # them genuinely failed.
    real_red = _detail(("changes", "success"), ("frontend", "success"),
                       ("lint-and-test-core", "failure"),
                       ("server-tests (1)", "success"), ("lint-and-test", "failure"))
    assert classify(_pr(merge_state_status="BLOCKED", checks="failing",
                        checks_detail=real_red)) == "failing_ci"
    assert classify(_pr(merge_state_status="CLEAN", checks="failing",
                        checks_detail=real_red)) == "failing_ci"


def test_classify_without_check_detail_keeps_old_behaviour():
    # No per-check data (the GitHub App lacks checks:read, or a daemon→edge
    # payload predating this field) → fail CLOSED to the existing behaviour
    # rather than silently switching PR Doctor off.
    assert classify(_pr(merge_state_status="BLOCKED", checks="failing",
                        checks_detail=())) == "failing_ci"


def test_unproven_guard_only_gates_failing_ci():
    # A conflict or a behind branch is a property of the BRANCH, not of any
    # check-run verdict, so a cancelled/pending rollup must not defer it.
    assert classify(_pr(mergeable="CONFLICTING", checks="failing",
                        checks_detail=_SUPERSEDED_SHA_CHECKS)) == "merge_conflict"
    assert classify(_pr(merge_state_status="BEHIND", checks="failing",
                        checks_detail=_SUPERSEDED_SHA_CHECKS)) == "out_of_date"


def test_required_failure_with_pending_sibling_is_failing_ci():
    # A real (non-rollup) failure is evidence even while a sibling is pending.
    checks = _detail(("ci / server-tests (1)", "failure"),
                     ("ci / server-tests (2)", "pending"))
    info = _pr(merge_state_status="BLOCKED", checks="failing", checks_detail=checks)
    assert ci_red_is_unproven(info) is False
    assert classify(info) == "failing_ci"


def test_rollup_only_failure_with_cancelled_inputs_stays_unproven():
    # The #2218 shape: only the rollup aggregators are red, inputs were cancelled.
    checks = _detail(("changes", "success"), ("server-tests (1)", "cancelled"),
                     ("ci / ci-gate", "failure"), ("ci", "failure"))
    info = _pr(merge_state_status="BLOCKED", checks="failing", checks_detail=checks)
    assert ci_red_is_unproven(info) is True
    assert classify(info) is None


def test_ci_red_is_unproven_predicate():
    assert ci_red_is_unproven(_pr(checks="failing",
                                  checks_detail=_SUPERSEDED_SHA_CHECKS)) is True
    assert ci_red_is_unproven(_pr(checks="failing",
                                  checks_detail=_detail(("a", "pending")))) is True
    assert ci_red_is_unproven(_pr(checks="failing",
                                  checks_detail=_detail(("a", "failure")))) is False
    assert ci_red_is_unproven(_pr(checks="failing", checks_detail=())) is False


# ---------------------------------------------------------------------------
# Task 2: RecoveryAction dataclasses + plan_recovery risk-gating
# ---------------------------------------------------------------------------
from server.automations.pr_doctor_engine import (
    plan_recovery, Notify, Propose, Mechanical, SessionFix, GiveUp,
)

_CFG = {
    "enabled_repos": [], "max_attempts": 3, "mechanical_attempts": 2,
    "auto_update_out_of_date": True, "auto_fix_failing_ci": True,
    "auto_resolve_conflicts": False,
}


def test_mode_off_is_notify():
    assert isinstance(plan_recovery("failing_ci", "off", _CFG, {}), Notify)


def test_blocked_is_always_notify():
    assert isinstance(plan_recovery("blocked", "auto", _CFG, {}), Notify)


def test_stuck_enqueue_auto_is_mechanical():
    cfg = {**_CFG, "auto_fix_stuck_enqueue": True}
    a = plan_recovery("stuck_enqueue", "auto", cfg, {})
    assert isinstance(a, Mechanical) and a.kind == "stuck_enqueue"


def test_stuck_enqueue_auto_falls_back_to_propose_when_not_opted_in():
    # Flag absent (or False) → propose but don't auto-act.
    a = plan_recovery("stuck_enqueue", "auto", _CFG, {})
    assert isinstance(a, Propose) and a.kind == "stuck_enqueue"


def test_stuck_enqueue_propose_mode_proposes():
    a = plan_recovery("stuck_enqueue", "propose", _CFG, {})
    assert isinstance(a, Propose) and a.kind == "stuck_enqueue"


def test_propose_mode_proposes_every_mode():
    for fm in ("merge_conflict", "out_of_date", "failing_ci"):
        a = plan_recovery(fm, "propose", _CFG, {})
        assert isinstance(a, Propose) and a.kind == fm


def test_auto_mechanical_out_of_date():
    a = plan_recovery("out_of_date", "auto", _CFG, {})
    assert isinstance(a, Mechanical) and a.kind == "out_of_date"


def test_auto_session_failing_ci():
    a = plan_recovery("failing_ci", "auto", _CFG, {})
    assert isinstance(a, SessionFix) and a.kind == "failing_ci"


def test_auto_conflict_falls_back_to_propose_when_not_opted_in():
    a = plan_recovery("merge_conflict", "auto", _CFG, {})
    assert isinstance(a, Propose)  # auto_resolve_conflicts=False → propose


def test_auto_conflict_session_when_opted_in():
    cfg = {**_CFG, "auto_resolve_conflicts": True}
    a = plan_recovery("merge_conflict", "auto", cfg, {})
    assert isinstance(a, SessionFix) and a.kind == "merge_conflict"


def test_gave_up_state_is_notify():
    a = plan_recovery("failing_ci", "auto", _CFG, {"gave_up": True})
    assert isinstance(a, Notify)


def test_session_attempts_exhausted_gives_up():
    # Give-up keys on the MONOTONIC total, not the re-armable `attempts`.
    a = plan_recovery("failing_ci", "auto", _CFG, {"total_attempts": 3})
    assert isinstance(a, GiveUp)


def test_mechanical_attempts_exhausted_gives_up():
    a = plan_recovery("out_of_date", "auto", _CFG, {"total_mechanical": 2})
    assert isinstance(a, GiveUp)


def test_rearmable_attempts_do_not_drive_give_up():
    # A high re-armable counter with a zero monotonic total must NOT give up:
    # only the total ceiling drives give-up (the async-inject regression guard).
    a = plan_recovery("failing_ci", "auto", _CFG, {"attempts": 99, "total_attempts": 0})
    assert isinstance(a, SessionFix)
    m = plan_recovery("out_of_date", "auto", _CFG, {"mechanical_attempts": 99, "total_mechanical": 0})
    assert isinstance(m, Mechanical)


# ---------------------------------------------------------------------------
# Task 3: Per-target state machine — re-arm, attempt accounting, terminate
# ---------------------------------------------------------------------------
from server.automations.pr_doctor_engine import (
    apply_rearm, record_attempt, target_terminal,
)


def test_rearm_on_external_push_resets():
    state = {"attempts": 2, "gave_up": True, "last_head_sha": "old", "last_action_sha": "act"}
    out = apply_rearm(state, _pr(head_sha="brand-new", checks="failing", merge_state_status="CLEAN"))
    assert out["attempts"] == 0 and out["gave_up"] is False
    assert out["last_head_sha"] == "brand-new"


def test_no_rearm_when_head_is_our_own_action_sha():
    # PR Doctor's own fix pushed "act" → must NOT reset (else gave_up never reached)
    state = {"attempts": 2, "last_head_sha": "old", "last_action_sha": "act", "last_failure": "failing_ci"}
    out = apply_rearm(state, _pr(head_sha="act", checks="failing", merge_state_status="CLEAN"))
    assert out["attempts"] == 2 and not out.get("gave_up")


def test_rearm_on_changed_failure_class():
    state = {"attempts": 2, "last_head_sha": "same", "last_action_sha": "", "last_failure": "failing_ci"}
    out = apply_rearm(state, _pr(head_sha="same", merge_state_status="BEHIND"))
    assert out["attempts"] == 0  # failing_ci → out_of_date is a new problem


def test_record_attempt_increments_right_counter_and_records_sha():
    from server.automations.pr_doctor_engine import SessionFix, Mechanical
    s = record_attempt({}, SessionFix("failing_ci"), "sha1")
    assert s["attempts"] == 1 and s["last_action_sha"] == "sha1"
    m = record_attempt({}, Mechanical("out_of_date"), "sha2")
    assert m["mechanical_attempts"] == 1 and m["last_action_sha"] == "sha2"


def test_record_attempt_increments_both_rearmable_and_monotonic():
    from server.automations.pr_doctor_engine import SessionFix, Mechanical
    s = record_attempt({}, SessionFix("failing_ci"), "sha1")
    assert s["attempts"] == 1 and s["total_attempts"] == 1
    m = record_attempt({}, Mechanical("out_of_date"), "sha2")
    assert m["mechanical_attempts"] == 1 and m["total_mechanical"] == 1


def test_rearm_resets_rearmable_but_preserves_monotonic_total():
    # apply_rearm on an external push resets the re-armable counters but the
    # monotonic totals are the re-arm-IMMUNE ceiling and must survive.
    state = {"attempts": 2, "total_attempts": 2, "mechanical_attempts": 1,
             "total_mechanical": 1, "last_head_sha": "old", "last_action_sha": "act"}
    out = apply_rearm(state, _pr(head_sha="brand-new", checks="failing", merge_state_status="CLEAN"))
    assert out["attempts"] == 0 and out["mechanical_attempts"] == 0
    assert out["total_attempts"] == 2 and out["total_mechanical"] == 1


def test_async_inject_loop_reaches_give_up_despite_rearm():
    """Regression: the async-inject gap. Each fix pushes a NEW (still-failing)
    head, so every poll's apply_rearm sees an "external" push and re-arms
    ``attempts`` to 0 — yet give-up MUST still fire once the monotonic
    ``total_attempts`` reaches max_attempts."""
    from server.automations.pr_doctor_engine import SessionFix
    cfg = _CFG  # max_attempts=3, auto_fix_failing_ci=True
    state: dict = {}
    injects = 0
    for i in range(10):
        info = _pr(head_sha=f"sha{i}", checks="failing", merge_state_status="CLEAN")
        state = apply_rearm(state, info)
        action = plan_recovery("failing_ci", "auto", cfg, state)
        if isinstance(action, GiveUp):
            break
        assert isinstance(action, SessionFix)
        # The re-armable counter keeps getting re-armed to 0 each external-looking push.
        assert state.get("attempts", 0) == 0
        state = record_attempt(state, action, info.head_sha)
        injects += 1
    assert isinstance(action, GiveUp)
    assert injects == cfg["max_attempts"]  # exactly max_attempts injections, then give up
    assert state["total_attempts"] == cfg["max_attempts"]


def test_target_terminal():
    assert target_terminal(_pr(state="merged")) is True
    assert target_terminal(_pr(state="closed")) is True
    assert target_terminal(_pr(state="open")) is False


def test_plan_recovery_total_on_empty_config():
    from server.automations.pr_doctor_engine import plan_recovery, SessionFix
    # auto + empty config: flags default falsy → Propose fallback (no KeyError)
    from server.automations.pr_doctor_engine import Propose
    assert isinstance(plan_recovery("failing_ci", "auto", {}, {}), Propose)
    # with the flag on but caps missing → uses defaults, still no KeyError
    assert isinstance(plan_recovery("failing_ci", "auto", {"auto_fix_failing_ci": True}, {}), SessionFix)


# ---------------------------------------------------------------------------
# Phase 4 (issue #806): @claude comment-command failure mode
# ---------------------------------------------------------------------------
from server.automations.pr_doctor_engine import classify_comment_command


def test_classify_comment_command_with_at_claude_fix():
    assert classify_comment_command("@claude fix the null check") == "comment_command"


def test_classify_comment_command_in_multiline_comment():
    body = "Thanks for the PR!\n\n@claude fix the off-by-one here\n\nOtherwise LGTM."
    assert classify_comment_command(body) == "comment_command"


def test_classify_comment_command_no_directive():
    assert classify_comment_command("LGTM!") is None
    assert classify_comment_command("") is None
    assert classify_comment_command("Mention @claude without a verb?") is None


def test_comment_command_is_in_failure_priority():
    from server.automations.pr_doctor_engine import FAILURE_PRIORITY
    assert "comment_command" in FAILURE_PRIORITY


def test_comment_command_is_lowest_priority():
    from server.automations.pr_doctor_engine import FAILURE_PRIORITY
    assert FAILURE_PRIORITY.index("comment_command") == len(FAILURE_PRIORITY) - 1


def test_plan_recovery_comment_command_auto_when_opted_in():
    cfg = {**_CFG, "auto_fix_comment_commands": True}
    a = plan_recovery("comment_command", "auto", cfg, {})
    assert isinstance(a, SessionFix) and a.kind == "comment_command"


def test_plan_recovery_comment_command_auto_falls_back_to_propose_when_not_opted_in():
    a = plan_recovery("comment_command", "auto", _CFG, {})
    assert isinstance(a, Propose) and a.kind == "comment_command"


def test_plan_recovery_comment_command_propose_mode():
    a = plan_recovery("comment_command", "propose", _CFG, {})
    assert isinstance(a, Propose) and a.kind == "comment_command"


def test_plan_recovery_comment_command_off_mode_is_notify():
    a = plan_recovery("comment_command", "off", _CFG, {})
    assert isinstance(a, Notify)


# ---------------------------------------------------------------------------
# #2912 / #2920: dispatch dedupe on (PR, kind, head SHA), and the live-state gate
# ---------------------------------------------------------------------------

def test_2912_conflict_dedupe_survives_a_failure_class_flip_at_the_same_head():
    """#2912: a conflict fix dispatched at head H must not re-fire at H.

    The resolved PR flickered between classes on successive snapshots
    (merge_conflict -> failing_ci -> merge_conflict, same head). ``apply_rearm``
    zeroes ``attempts`` on every class change, which used to re-open the
    per-head one-shot guard and dispatch the identical conflict prompt again."""
    from server.automations.pr_doctor_engine import SessionFix, acted_at_head

    conflict = _pr(head_sha="H", mergeable="CONFLICTING", merge_state_status="DIRTY")
    red = _pr(head_sha="H", checks="failing", merge_state_status="CLEAN")
    st = record_attempt(apply_rearm({}, conflict), SessionFix("merge_conflict"), "H")
    st = apply_rearm(st, red)          # class flip at the same head re-arms `attempts`
    st = apply_rearm(st, conflict)
    assert acted_at_head(st, SessionFix("merge_conflict"), "H") is True


def test_2912_a_new_head_re_arms_the_kind_dedupe():
    from server.automations.pr_doctor_engine import SessionFix, acted_at_head

    st = record_attempt({}, SessionFix("merge_conflict"), "H")
    st = apply_rearm(st, _pr(head_sha="H2", mergeable="CONFLICTING", merge_state_status="DIRTY"))
    assert acted_at_head(st, SessionFix("merge_conflict"), "H2") is False


def test_2912_dedupe_is_per_kind_at_one_head():
    """A conflict that appears at H after a CI fix at H (the base moved) is a new
    problem, not a repeat — the dedupe key carries the kind."""
    from server.automations.pr_doctor_engine import SessionFix, acted_at_head

    st = record_attempt({}, SessionFix("failing_ci"), "H")
    # The CI fix was a rerun (no push); a class change re-armed the counters.
    st = {**st, "attempts": 0}
    assert acted_at_head(st, SessionFix("merge_conflict"), "H") is False
    assert acted_at_head(st, SessionFix("failing_ci"), "H") is True


def test_2920_live_state_gate_skips_merged_closed_green_and_moved_prs():
    from server.automations.pr_doctor_engine import stale_dispatch_reason

    snap = _pr(head_sha="H", checks="failing", merge_state_status="CLEAN")
    assert stale_dispatch_reason("failing_ci", snap, snap) is None
    assert stale_dispatch_reason("failing_ci", snap, None) is None  # live read failed: fail open
    assert stale_dispatch_reason(
        "failing_ci", snap, _pr(head_sha="H", state="merged", checks="passing")) == "merged"
    assert stale_dispatch_reason(
        "failing_ci", snap, _pr(head_sha="H", state="closed", checks="failing")) == "closed"
    assert stale_dispatch_reason(
        "failing_ci", snap, _pr(head_sha="H", checks="passing")) == "resolved"
    pending = _pr(head_sha="H", checks="pending", merge_state_status="BLOCKED",
                  checks_detail=_detail(("server-tests (2)", "pending"), ("lint", "success")))
    assert stale_dispatch_reason("failing_ci", snap, pending) == "resolved"
    assert stale_dispatch_reason(
        "failing_ci", snap, _pr(head_sha="H2", checks="failing")) == "head_moved"


def test_2912_live_state_gate_skips_a_conflict_that_is_now_mergeable():
    from server.automations.pr_doctor_engine import stale_dispatch_reason

    snap = _pr(head_sha="H", mergeable="CONFLICTING", merge_state_status="DIRTY")
    assert stale_dispatch_reason("merge_conflict", snap, snap) is None
    # The literal live read from #2912's second and third dispatch.
    live = _pr(head_sha="H", mergeable="MERGEABLE", merge_state_status="BLOCKED",
               checks="pending")
    assert stale_dispatch_reason("merge_conflict", snap, live) == "resolved"


# --- stuck checks (#3159) ---------------------------------------------------

from datetime import datetime, timedelta, timezone  # noqa: E402

_NOW = datetime(2026, 10, 27, 18, 0, tzinfo=timezone.utc)


def _ago(minutes: int) -> str:
    return (_NOW - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def _blocked(*checks: CheckDetail, rollup: str = "pending") -> PullRequestInfo:
    return _pr(merge_state_status="BLOCKED", checks=rollup, checks_detail=tuple(checks))


def test_pending_check_started_long_ago_is_stuck_checks():
    info = _blocked(CheckDetail("ci-gate", "pending", started_at=_ago(19 * 60)))
    assert engine.classify(info, _NOW) == "stuck_checks"
    # #3723: no longer alert-only — auto mode re-runs the stuck workflow.
    assert engine.plan_recovery("stuck_checks", "auto", {}, {}) == engine.Mechanical("stuck_checks")


def test_recent_pending_check_still_waits():
    info = _blocked(CheckDetail("ci-gate", "pending", started_at=_ago(10)))
    assert engine.classify(info, _NOW) == "blocked"


def test_pending_check_without_timestamp_never_stuck():
    assert engine.classify(_blocked(CheckDetail("ci-gate", "pending")), _NOW) == "blocked"


def test_all_cancelled_long_ago_is_stuck_checks():
    info = _blocked(CheckDetail("ci", "cancelled", completed_at=_ago(300)),
                    CheckDetail("unit", "cancelled", completed_at=_ago(300)),
                    rollup="failing")
    assert engine.classify(info, _NOW) == "stuck_checks"


def test_fresh_cancellation_is_not_stuck():
    info = _blocked(CheckDetail("ci", "cancelled", completed_at=_ago(5)), rollup="failing")
    assert engine.classify(info, _NOW) is None


def test_real_failure_beside_old_cancellation_is_not_called_stuck():
    # A real failure is evidence even beside an old cancellation: failing_ci,
    # not stuck_checks and no longer deferred as unproven.
    info = _blocked(CheckDetail("ci", "cancelled", completed_at=_ago(300)),
                    CheckDetail("unit", "failure"), rollup="failing")
    assert engine.classify(info, _NOW) == "failing_ci"


def test_rollup_failure_with_long_cancelled_inputs_is_stuck_checks():
    # #3159 cancelled arm: only the aggregator failed, every input was cancelled
    # more than 120 minutes ago, nothing newer is coming.
    info = _blocked(CheckDetail("server-tests (1)", "cancelled", completed_at=_ago(300)),
                    CheckDetail("lint-and-test", "failure"), rollup="failing")
    assert engine.classify(info, _NOW) == "stuck_checks"


# --- definite failure beside a pending sibling (#3723) ----------------------


def test_real_failure_beside_a_running_check_is_failing_ci_under_a_pending_rollup():
    # KinDash#22521: GitHub's rollup reads PENDING while any check runs, even
    # after the integration shards failed. The red is earned and the PR is
    # BLOCKED, so PR Doctor fixes it now instead of waiting on the slow sibling.
    info = _blocked(
        CheckDetail("integration-tests / test: integration (1/2)", "failure",
                    completed_at=_ago(30)),
        CheckDetail("integration-tests / test: integration (2/2)", "failure",
                    completed_at=_ago(31)),
        CheckDetail("pr-affected-tests / test: affected unit+server", "pending",
                    started_at=_ago(40)),
        CheckDetail("ci-gate", "pending", started_at=_ago(45)),
        rollup="pending")
    assert engine.classify(info, _NOW) == "failing_ci"


def test_definite_failure_wins_over_a_stuck_sibling():
    info = _blocked(CheckDetail("unit", "failure", completed_at=_ago(200)),
                    CheckDetail("e2e", "pending", started_at=_ago(19 * 60)))
    assert engine.classify(info, _NOW) == "failing_ci"


def test_only_a_rollup_failure_beside_a_running_check_still_waits():
    # The #2218 shape: the aggregator went red because an input is still in
    # flight. Not evidence — keep waiting.
    info = _blocked(CheckDetail("ci-gate", "failure"),
                    CheckDetail("server-tests (1)", "pending", started_at=_ago(10)))
    assert engine.classify(info, _NOW) == "blocked"


def test_advisory_failure_on_an_unstable_pr_is_still_not_actionable():
    # UNSTABLE: every required check passed; a red non-required check alone is
    # not PR Doctor's job, pending sibling or not.
    info = _pr(merge_state_status="UNSTABLE", checks="pending",
               checks_detail=(CheckDetail("e2e", "failure"),
                              CheckDetail("py3.14", "pending", started_at=_ago(5))))
    assert engine.classify(info, _NOW) is None


# --- stuck checks: capped re-run, then investigate (#3723) ------------------


def _st(head="H", **kw) -> dict:
    return {"last_head_sha": head, **kw}


def test_stuck_plan_off_and_propose_and_flag():
    assert isinstance(engine.plan_recovery("stuck_checks", "off", {}, _st()), engine.Notify)
    assert engine.plan_recovery("stuck_checks", "propose", {}, _st()) == engine.Propose("stuck_checks")
    assert engine.plan_recovery("stuck_checks", "auto", {"auto_rerun_stuck_checks": False},
                                _st()) == engine.Propose("stuck_checks")
    assert isinstance(engine.plan_recovery("stuck_checks", "auto", {}, _st(gave_up=True)),
                      engine.Notify)


def test_stuck_reruns_are_capped_per_head_then_escalate_to_a_session():
    cfg = {"max_stuck_reruns": 2}
    st = _st()
    assert engine.plan_recovery("stuck_checks", "auto", cfg, st, _NOW) == engine.Mechanical("stuck_checks")
    st = engine.record_stuck_rerun(st, "H", _NOW - timedelta(hours=3))
    assert engine.stuck_reruns_at(st, "H") == 1
    assert engine.plan_recovery("stuck_checks", "auto", cfg, st, _NOW) == engine.Mechanical("stuck_checks")
    st = engine.record_stuck_rerun(st, "H", _NOW - timedelta(hours=2))
    assert engine.stuck_reruns_at(st, "H") == 2
    # Budget spent at this head: investigate the hang instead of re-running again.
    assert engine.plan_recovery("stuck_checks", "auto", cfg, st, _NOW) == engine.SessionFix("stuck_checks")
    # ...still bounded by the session-fix ceiling.
    assert isinstance(engine.plan_recovery("stuck_checks", "auto", {**cfg, "max_attempts": 1},
                                           {**st, "total_attempts": 1}, _NOW), engine.GiveUp)


def test_stuck_rerun_dedupe_holds_through_the_cooldown_on_the_same_head():
    st = engine.record_stuck_rerun(_st(), "H", _NOW - timedelta(minutes=2))
    # The poll cache can still show the old stuck run right after the re-run.
    assert isinstance(engine.plan_recovery("stuck_checks", "auto", {}, st, _NOW), engine.Notify)
    later = _NOW + engine.STUCK_RERUN_COOLDOWN
    assert engine.plan_recovery("stuck_checks", "auto", {}, st, later) == engine.Mechanical("stuck_checks")


def test_stuck_rerun_budget_is_per_head():
    st = engine.record_stuck_rerun(engine.record_stuck_rerun(_st(), "H", _NOW), "H", _NOW)
    assert engine.stuck_reruns_at(st, "H") == 2
    # A new head (a push) starts a fresh budget.
    assert engine.stuck_reruns_at(st, "H2") == 0
    moved = {**st, "last_head_sha": "H2"}
    assert engine.plan_recovery("stuck_checks", "auto", {}, moved, _NOW) == engine.Mechanical("stuck_checks")
    assert engine.stuck_reruns_at(engine.record_stuck_rerun(moved, "H2", _NOW), "H2") == 1


def test_stuck_reruns_do_not_touch_the_update_branch_budget():
    st = _st(total_mechanical=99)
    assert engine.plan_recovery("stuck_checks", "auto", {"mechanical_attempts": 2}, st, _NOW) \
        == engine.Mechanical("stuck_checks")
    assert engine.record_stuck_rerun(st, "H", _NOW)["total_mechanical"] == 99


def test_select_stuck_runs_picks_old_live_and_old_cancelled_newest_per_workflow():
    runs = [
        # CI: superseded attempt (older id) and the newest, stuck in progress.
        {"id": 1, "workflow_id": 10, "status": "completed", "conclusion": "cancelled",
         "updated_at": _ago(500)},
        {"id": 5, "workflow_id": 10, "status": "in_progress", "run_started_at": _ago(180)},
        # The gate workflow parked waiting on it.
        {"id": 6, "workflow_id": 20, "status": "in_progress", "run_started_at": _ago(170)},
        # A fresh run is not stuck.
        {"id": 7, "workflow_id": 30, "status": "in_progress", "run_started_at": _ago(10)},
        # Finished green: never touched.
        {"id": 8, "workflow_id": 40, "status": "completed", "conclusion": "success",
         "updated_at": _ago(300)},
        # Old cancellation with nothing newer.
        {"id": 9, "workflow_id": 50, "status": "completed", "conclusion": "cancelled",
         "updated_at": _ago(300)},
        # No timestamps: fails closed.
        {"id": 11, "workflow_id": 60, "status": "queued"},
    ]
    assert [r["id"] for r in engine.select_stuck_runs(runs, _NOW)] == [5, 6, 9]


def test_stuck_session_fix_is_stale_once_the_checks_recover():
    snap = _blocked(CheckDetail("ci-gate", "pending", started_at=_ago(19 * 60)))
    snap = _pr(**{**snap.__dict__, "head_sha": "H"})
    live = _pr(head_sha="H", checks="passing", merge_state_status="CLEAN")
    assert engine.stale_dispatch_reason("stuck_checks", snap, live) == "resolved"
