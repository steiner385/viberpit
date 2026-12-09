"""Pure PR Doctor decision engine — no I/O, never raises into the poller.

classify(info) -> failure mode; plan_recovery(...) -> a RecoveryAction the
orchestrator (Plan B) executes; plus per-target retry/re-arm/terminate helpers.
v1 handles failing CI, out-of-date branch, and merge conflict; checks that
outlive ``STUCK_CHECK_AFTER`` classify as ``stuck_checks`` (#3159), which PR
Doctor answers with a capped cancel-and-re-run of the stuck workflow runs and,
once that cap is spent at a head, a session that investigates the hang (#3723).

``ci_red_is_unproven`` (issue #2218) is the freshness half of ``failing_ci``: a
rollup can read FAILURE because its checks were CANCELLED (a push superseded the
run) or have not reported yet, and neither is evidence the branch is broken.

v2 (issue #806) adds ``comment_command`` — an ``@claude`` review comment on an
otherwise-healthy Initiative PR spawns a targeted fix session. It is lowest
priority: a PR with failing CI or a merge conflict gets the real fix first, and
comment-command fixes only fire once the PR is otherwise green.

Give-up accounting — why a monotonic ceiling:
Fix injection is ASYNC. ``record_attempt`` records the PRE-fix head_sha, so when
the agent's fix pushes a NEW (still-failing) head, the next poll's ``apply_rearm``
sees an unknown sha and cannot tell "our own fix's push" apart from "an external
human push" — both look external → it re-arms ``attempts`` to 0. If give-up keyed
on the re-armable counter it would never fire (each attempt re-arms itself away).
So give-up keys on a MONOTONIC, re-arm-IMMUNE total (``total_attempts`` /
``total_mechanical``) — the count of distinct injections over the PR's lifetime.
It is sticky: once the ceiling is reached PR Doctor stops auto-acting and hands
off via needs-human (a human who keeps pushing after N failed attempts is already
in the loop). The re-armable ``attempts`` still exists — it drives the
orchestrator's per-head one-shot guard — but no longer drives give-up."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from server.automations.cicd.systemic import normalize_job
from server.github.pr_status import PullRequestInfo
from server.pipeline.stage import is_required_ci_red

# First match wins — conflict before CI (never fight CI on an unmergeable branch).
# ``comment_command`` is last: fires only when the PR is otherwise green.
FAILURE_PRIORITY = ("blocked", "stuck_checks", "stuck_enqueue", "merge_conflict",
                    "out_of_date", "failing_ci", "comment_command")


# Check-run conclusions that carry NO verdict about the branch: the check either
# has not reported yet ("pending" — a null GraphQL conclusion, i.e. QUEUED or
# IN_PROGRESS) or was killed before it could ("cancelled").
_NO_VERDICT = frozenset({"pending", "cancelled"})


# Aggregator jobs that turn red only because their inputs did (cancelled or
# still running): ``lint-and-test`` is this repo's ``if: always()`` aggregator
# over lint-and-test-core + server-tests; ``ci``/``ci-gate`` are KinDash's. A
# failure on one of these is not evidence of its own.
ROLLUP_CHECKS = frozenset({"ci", "ci-gate", "lint-and-test"})

# ``pr_status`` normalizes GraphQL TIMED_OUT/ERROR/STARTUP_FAILURE to "failure",
# so "timed_out" is listed only as a defensive match for un-normalized payloads.
_FAILED = frozenset({"failure", "timed_out"})


def _has_no_verdict(info: PullRequestInfo) -> bool:
    return any(c.conclusion in _NO_VERDICT for c in info.checks_detail)


def _has_real_failure(info: PullRequestInfo) -> bool:
    return any(c.conclusion in _FAILED
               and normalize_job(c.name) not in ROLLUP_CHECKS
               for c in info.checks_detail)


def ci_red_is_unproven(info: PullRequestInfo) -> bool:
    """True when *info*'s red rollup is not evidence that the branch is broken (#2218).

    Also guards the ``stuck_enqueue`` arm of ``classify`` (#2324): a still-in-flight
    check makes BLOCKED+armed+not-in-queue indistinguishable from a genuinely
    silently-refused enqueue, so the same freshness test applies there too.

    ``checks == "failing"`` comes from ``statusCheckRollup.state``, which goes
    FAILURE as soon as ANY context is non-green — including a context that never
    produced a verdict. Two shapes make that red a lie, and both are readable off
    the ``checks_detail`` the poller already fetches:

    * **Still in flight.** A check with conclusion ``pending`` has not reported.
      Acting now dispatches a repair session against a partial result that
      usually resolves itself a few minutes later (seen repeatedly on PRs whose
      slowest ``server-tests`` shard was simply still running).
    * **Superseded.** ``.github/workflows/ci.yml`` sets ``cancel-in-progress:
      true`` for non-``master`` refs, so a second push inside a CI cycle cancels
      the first run's jobs. GitHub's rollup counts CANCELLED as FAILURE, and the
      ``if: always()`` ``lint-and-test`` aggregator converts those cancellations
      into a hard ``failure`` on a *required* context — so the superseded sha
      reads ``BLOCKED`` + failing even though nothing about the diff is wrong.
      PR #2213 (2026-09-22) burned a dispatched session exactly this way: its
      sha ``42b60b37`` carried five ``cancelled`` jobs and one aggregator
      ``failure`` while the run on the real head went fully green.

    Deliberately NOT fixed in the workflow: an aggregator reporting ``success``
    for a required shard that never finished would let branch protection merge an
    unverified sha. The guard belongs here.

    Known trade-off: a repo whose matrix uses ``fail-fast: true`` cancels the
    surviving shards when one genuinely fails, which reads the same way and
    defers a real ``failing_ci``. This repo's matrix is ``fail-fast: false``
    (``.github/workflows/ci.yml``), and deferring a real red costs a poll cycle
    while acting on a fake one costs a session and risks a junk commit pushed to
    a healthy branch — so the guard errs toward deferring.

    A genuine failure on a non-rollup check (``failure``/``timed_out``, name
    normalized with ``normalize_job`` and not in ``ROLLUP_CHECKS``) is evidence
    by itself, so it overrides a pending or cancelled sibling: the red is proven
    and PR Doctor may act while the rest of the run finishes. A failure only on
    the rollup aggregators (``ci``/``ci-gate``, or this repo's ``lint-and-test``;
    the #2218 shape) still defers.

    Fails CLOSED: with no per-check data at all (a GitHub App without
    ``checks:read``, or a daemon→edge payload that carries none) this returns
    False and ``classify`` keeps its previous behaviour.
    """
    if _has_real_failure(info):
        return False
    return _has_no_verdict(info)


# A check that has had no verdict this long will not get one on its own. Twice
# the longest workflow timeout in use (60 min) — a GitHub billing outage left
# KinDash#19920 BLOCKED for ~19 h behind a ``ci-gate`` run that never finished.
STUCK_CHECK_AFTER = timedelta(minutes=120)


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def checks_are_stuck(info: PullRequestInfo, now: datetime | None = None) -> bool:
    """True when the red/blocked rollup rests on checks that will never report (#3159).

    ``ci_red_is_unproven`` defers to a pending or cancelled check forever; this is
    its staleness cutoff. Stuck means either:

    * a check still ``pending`` that STARTED more than ``STUCK_CHECK_AFTER`` ago
      (a run whose job was refused or lost never completes), or
    * no check is pending, none earned a ``failure``, and the cancelled ones were
      all cancelled more than ``STUCK_CHECK_AFTER`` ago — nothing newer is coming
      for this head sha, so waiting for a re-run is waiting for nobody.

    Fails CLOSED like ``ci_red_is_unproven``: a check without timestamps is never
    called stuck.
    """
    now = now or datetime.now(timezone.utc)
    cutoff = now - STUCK_CHECK_AFTER
    pending = [c for c in info.checks_detail if c.conclusion == "pending"]
    if pending:
        return any((t := _parse_ts(c.started_at)) is not None and t < cutoff
                   for c in pending)
    if _has_real_failure(info):
        return False
    cancelled = [c for c in info.checks_detail if c.conclusion == "cancelled"]
    stamps = [_parse_ts(c.completed_at) for c in cancelled]
    return bool(cancelled) and all(t is not None and t < cutoff for t in stamps)


def classify(info: PullRequestInfo, now: datetime | None = None) -> str | None:
    """Return the v1 failure mode for *info*, or None (terminal/draft/healthy).
    Pure + total. Checks are evaluated in FAILURE_PRIORITY order (blocked →
    merge_conflict → out_of_date → failing_ci) — keep in sync with that constant.

    ``failing_ci`` additionally requires that some check-run actually EARNED the
    red — see ``ci_red_is_unproven`` (#2218). Unproven checks that have outlived
    ``STUCK_CHECK_AFTER`` classify as ``stuck_checks`` instead of waiting forever
    (#3159)."""
    if info.state in ("merged", "closed"):
        return None
    if info.merge_state_status == "DRAFT" or info.is_draft:
        return None
    if info.merge_state_status == "BLOCKED":
        # BLOCKED gates the merge, but the CAUSE splits three ways:
        # 1. A failing *required* status check (branch protection) → failing_ci.
        #    A failing check is exactly what PR Doctor fixes, so classify it
        #    actionably rather than as a review gate.
        # 2. Armed + not in queue → stuck_enqueue: GitHub silently refused to
        #    enqueue the PR (e.g. a shadowed required check). A mechanical re-arm
        #    often unsticks it. This is NOT a human review gate.
        # 3. Everything else (review/approval required) → blocked: notify only.
        if ci_red_is_unproven(info) and checks_are_stuck(info, now):
            return "stuck_checks"
        if info.checks == "failing":
            # A red no check-run earned is not a repair job — and must not drop
            # through to the stuck_enqueue arm below either, or an armed PR whose
            # run was merely superseded gets a mechanical update-branch pushed at
            # it (PR #2213 was armed and not in a queue). Wait for the next poll.
            return None if ci_red_is_unproven(info) else "failing_ci"
        if info.checks == "pending" and _has_real_failure(info):
            # #3723: GitHub's rollup reads PENDING, not FAILURE, while ANY check is
            # still running, even after a sibling has failed. KinDash#22521 had
            # both integration shards red while one affected-tests job ran on for
            # 30+ minutes, so the PR read "blocked" and PR Doctor never acted. A
            # failure a non-rollup check earned is already evidence (see
            # ``ci_red_is_unproven``); BLOCKED says a required gate is not green,
            # so the red is blocking the merge. Act now rather than wait for a
            # slow (or never-finishing) sibling.
            return "failing_ci"
        # Same freshness guard as the failing_ci arm above, and for the same
        # reason: this repo has no real GitHub merge queue (`in_merge_queue` is
        # never true), so "armed + BLOCKED + not in queue" is indistinguishable
        # from "a required check is still mid-run" at a single snapshot — every
        # PR with auto-merge enabled is BLOCKED for the first several minutes of
        # its life purely because its checks haven't all reported yet. Only a
        # check that has genuinely reported (or a required check that never
        # shows up at all — the shadowed-check case this arm exists for) leaves
        # `ci_red_is_unproven` False. Caught live on #2324: opened, auto-merge
        # armed, checks still running — misclassified as stuck_enqueue within
        # two minutes and "fixed" with a needless branch update, which gated
        # the whole product's Backlog Runner capacity on nothing.
        if info.auto_merge_enabled and not info.in_merge_queue and not _has_no_verdict(info):
            return "stuck_enqueue"
        return "blocked"  # review/approval gate — notify only (non-goal to approve)
    if info.mergeable == "CONFLICTING" or info.merge_state_status == "DIRTY":
        return "merge_conflict"
    if info.merge_state_status == "BEHIND":
        # A PR in the merge queue cannot have its branch updated — GitHub rejects
        # update-branch with 422. Leave it alone; the queue will handle the merge.
        if info.in_merge_queue:
            return None
        return "out_of_date"
    # failing_ci only for a *required* failure: UNSTABLE = a non-required check is
    # red on a mergeable branch → not actionable. (merge_state_status is the
    # required-ness discriminator the poller always has; the rule itself is
    # stage.is_required_ci_red, shared with the completion bar and the board.)
    if is_required_ci_red(info.checks, info.merge_state_status, info.in_merge_queue):
        if ci_red_is_unproven(info) and checks_are_stuck(info, now):
            return "stuck_checks"
        return None if ci_red_is_unproven(info) else "failing_ci"
    return None


def classify_comment_command(comment_body: str) -> str | None:
    """Return ``"comment_command"`` when *comment_body* contains an ``@claude``
    directive, or ``None`` otherwise.  Pure + total.

    This is the PR Doctor bridge to ``review_policy.extract_at_claude_command``:
    it speaks the failure-mode vocabulary so the poller can pass the result
    straight to ``plan_recovery``. The orchestrator calls it on each unresolved
    review comment; the first match stops the scan (the poller feeds one comment
    at a time or a batch — callers normalise that before calling here).
    """
    from server.sdlc.review_policy import extract_at_claude_command
    return "comment_command" if extract_at_claude_command(comment_body) else None


# ---------------------------------------------------------------------------
# Recovery action dataclasses
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Notify:
    pass


@dataclass(frozen=True)
class Propose:
    kind: str  # the failure mode, surfaced as a one-tap action


@dataclass(frozen=True)
class Mechanical:
    kind: str  # "out_of_date" | "stuck_enqueue" | "stuck_checks" (a CI re-run)


@dataclass(frozen=True)
class SessionFix:
    kind: str  # "failing_ci" | "merge_conflict" | "comment_command" | "queue_group_failed"
    #            | "stuck_checks" (investigate a hang the re-runs did not clear)


@dataclass(frozen=True)
class GiveUp:
    pass


RecoveryAction = Notify | Propose | Mechanical | SessionFix | GiveUp

# Which failure modes are mechanical (no session) vs session-driven, and the
# config flag that gates each in auto mode.
_MECHANICAL = {"out_of_date", "stuck_enqueue"}
_AUTO_FLAG = {
    "out_of_date": "auto_update_out_of_date",
    "failing_ci": "auto_fix_failing_ci",
    "merge_conflict": "auto_resolve_conflicts",
    "stuck_enqueue": "auto_fix_stuck_enqueue",
    # comment_command: @claude fix directives on Initiative PRs (Phase 4 #806).
    "comment_command": "auto_fix_comment_commands",
    # queue_group_failed (#3617): a PR green on its own head that broke its
    # merge-queue group. Not a ``classify`` outcome — the group is judged as a
    # whole by ``pr_doctor_queue`` — but the fix runs through this same gate.
    "queue_group_failed": "auto_fix_queue_group_failures",
}


def plan_recovery(failure_mode: str | None, mode: str, config: dict,
                  state: dict, now: datetime | None = None) -> RecoveryAction:
    """Map a failure mode + automation mode + config + per-target state to an
    action. Pure + total. (Repo-scope gating happens in the orchestrator before
    this is called — see Plan B — so `enabled_repos` is not consulted here.)
    *now* only matters for ``stuck_checks`` (the re-run cooldown)."""
    if failure_mode is None:
        return Notify()
    if failure_mode == "blocked":
        # blocked: review required — never auto-act.
        return Notify()
    if mode == "off":
        return Notify()
    if state.get("gave_up"):
        return Notify()
    if mode == "propose":
        return Propose(kind=failure_mode)
    if failure_mode == STUCK:
        return _plan_stuck(config, state, now)
    # mode == "auto": gate risky modes; fall back to propose when the flag is off.
    # Use .get() so an unrecognised/future failure mode
    # produces a safe Notify() rather than a KeyError.
    flag_key = _AUTO_FLAG.get(failure_mode)
    if flag_key is None:
        return Notify()
    if not config.get(flag_key, False):
        return Propose(kind=failure_mode)
    mechanical = failure_mode in _MECHANICAL
    # Give up on the MONOTONIC total (re-arm-immune), not the re-armable counter:
    # with async inject our own fix's push is indistinguishable from an external
    # push, so only the total ceiling reliably bounds total injections.
    total_key = "total_mechanical" if mechanical else "total_attempts"
    cap = config.get("mechanical_attempts", 2) if mechanical else config.get("max_attempts", 3)
    if state.get(total_key, 0) >= cap:
        return GiveUp()
    return Mechanical(kind=failure_mode) if mechanical else SessionFix(kind=failure_mode)


# --- stuck checks: capped cancel-and-re-run, then investigate (#3723) ---------

STUCK = "stuck_checks"
# Per-target state: {"head": sha, "count": n, "at": iso} — the re-runs PR Doctor
# has issued at ``head``. Keyed on the head so a push starts a fresh budget, and
# deliberately separate from ``total_mechanical``: a re-run touches no branch, so
# it must not eat the update-branch budget (or be blocked by it).
STUCK_RERUNS = "stuck_reruns"
# A re-run's new checks are fresh, so they cannot read as stuck again for
# ``STUCK_CHECK_AFTER``; the cooldown covers the poll cache still showing the
# OLD stuck run for a cycle or two after the re-run was issued.
STUCK_RERUN_COOLDOWN = timedelta(minutes=15)
DEFAULT_MAX_STUCK_RERUNS = 2


def stuck_reruns_at(state: dict, head_sha: str | None) -> int:
    """How many stuck-check re-runs PR Doctor has issued at *head_sha*. Pure."""
    rec = state.get(STUCK_RERUNS) or {}
    return int(rec.get("count") or 0) if head_sha and rec.get("head") == head_sha else 0


def record_stuck_rerun(state: dict, head_sha: str, now: datetime | None = None) -> dict:
    """*state* with one more re-run counted at *head_sha*. Pure — a new dict."""
    at = (now or datetime.now(timezone.utc)).isoformat()
    return {**state, STUCK_RERUNS: {"head": head_sha,
                                    "count": stuck_reruns_at(state, head_sha) + 1, "at": at}}


def _plan_stuck(config: dict, state: dict, now: datetime | None) -> RecoveryAction:
    """Re-run while the per-head budget lasts, then hand the hang to a session.

    The head is ``last_head_sha``, which ``apply_rearm`` stamps from the PR being
    judged. Within ``STUCK_RERUN_COOLDOWN`` of the last re-run nothing happens: the
    snapshot can still be the pre-re-run one."""
    if not config.get("auto_rerun_stuck_checks", True):
        return Propose(kind=STUCK)
    head = state.get("last_head_sha")
    done = stuck_reruns_at(state, head)
    if done:
        at = _parse_ts((state.get(STUCK_RERUNS) or {}).get("at"))
        if at is None or (now or datetime.now(timezone.utc)) - at < STUCK_RERUN_COOLDOWN:
            return Notify()
    if done < int(config.get("max_stuck_reruns", DEFAULT_MAX_STUCK_RERUNS)):
        return Mechanical(kind=STUCK)
    if state.get("total_attempts", 0) >= config.get("max_attempts", 3):
        return GiveUp()
    return SessionFix(kind=STUCK)


_LIVE_RUN = frozenset({"queued", "in_progress", "waiting", "pending", "requested"})


def select_stuck_runs(runs: list[dict], now: datetime | None = None) -> list[dict]:
    """The workflow runs a stuck-check re-run should cancel and re-run. Pure.

    *runs* are GitHub REST ``actions/runs?head_sha=`` items for the PR's head. Only
    the newest run of each workflow counts (an older one was superseded). Picked:

    * a run still live (queued / in progress / waiting) that started more than
      ``STUCK_CHECK_AFTER`` ago — the run whose job never reports, and any gate
      run (KinDash's ``ops-ci-completion``) parked waiting on it;
    * a run that finished ``cancelled`` more than ``STUCK_CHECK_AFTER`` ago — the
      #3159 cancelled shape, where nothing newer is coming for this head.

    A run without a usable timestamp is never picked (fails closed)."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - STUCK_CHECK_AFTER
    newest: dict = {}
    for run in runs:
        key = run.get("workflow_id") or run.get("name")
        if key not in newest or (run.get("id") or 0) > (newest[key].get("id") or 0):
            newest[key] = run
    picked = []
    for run in newest.values():
        if run.get("status") in _LIVE_RUN:
            started = _parse_ts(run.get("run_started_at") or run.get("created_at"))
            if started is not None and started < cutoff:
                picked.append(run)
        elif run.get("status") == "completed" and run.get("conclusion") == "cancelled":
            ended = _parse_ts(run.get("updated_at"))
            if ended is not None and ended < cutoff:
                picked.append(run)
    return sorted(picked, key=lambda r: r.get("id") or 0)


# ---------------------------------------------------------------------------
# Per-target state machine helpers
# ---------------------------------------------------------------------------

# The durable (kind -> head SHA) dispatch dedupe, inside the per-target state row
# (#2912/#2920). Neither ``apply_rearm`` nor the recovery clear drops it — a new
# head is what re-arms it, by no longer matching.
ACTED_HEADS = "acted_heads"
# The session PR Doctor last dispatched (#3592). ``acted_heads`` says a fix was
# dispatched at a head; this says WHO, so the dedupe can be lifted once that
# session is gone and CI has failed again behind it. Kept across the recovery
# clear alongside ``acted_heads``.
ACTED_SESSION = "last_action_session"
# When PR Doctor last dispatched a MECHANICAL action (#3594). A mechanical attempt
# has no session whose end can lift the per-head dedupe, so the lift is time-based:
# once ``MECHANICAL_RETRY_AFTER`` has passed and the PR is still in the same failure
# at the same head, the attempt demonstrably did not work.
ACTED_AT = "last_action_at"
MECHANICAL_RETRY_AFTER = timedelta(minutes=10)

def apply_rearm(state: dict, info: PullRequestInfo) -> dict:
    """Reset attempt counters when the PR changed in a way that deserves fresh
    tries: an EXTERNAL push (head_sha not one PR Doctor itself produced) or a
    different failure class. Records the current head + failure class. Pure —
    returns a new dict."""
    out = dict(state)
    fm = classify(info)
    known_shas = {state.get("last_head_sha"), state.get("last_action_sha")}
    external_push = info.head_sha and info.head_sha not in known_shas
    changed_class = fm is not None and fm != state.get("last_failure")
    if external_push or changed_class:
        # Re-arm the per-head one-shot budget only. ``total_attempts`` /
        # ``total_mechanical`` are the re-arm-IMMUNE hard ceiling that drives
        # give-up; they are deliberately NOT reset here (carried through
        # untouched via the ``dict(state)`` copy).
        out["attempts"] = 0
        out["mechanical_attempts"] = 0
        out["gave_up"] = False
    out["last_head_sha"] = info.head_sha
    if fm is not None:
        out["last_failure"] = fm
    return out


def record_attempt(state: dict, action, head_sha: str) -> dict:
    """Consume one attempt of the right kind and record the resulting head as
    last_action_sha (so the next poll's apply_rearm won't treat our own push as
    external). Call ONLY after a real injection / gh success."""
    out = dict(state)
    if isinstance(action, Mechanical):
        out["mechanical_attempts"] = out.get("mechanical_attempts", 0) + 1
        # Monotonic, re-arm-immune ceiling — total distinct mechanical injections.
        out["total_mechanical"] = out.get("total_mechanical", 0) + 1
    else:  # SessionFix
        out["attempts"] = out.get("attempts", 0) + 1
        # Monotonic, re-arm-immune ceiling — total distinct session injections.
        out["total_attempts"] = out.get("total_attempts", 0) + 1
    out["last_action_sha"] = head_sha
    if isinstance(action, Mechanical):
        out[ACTED_AT] = datetime.now(timezone.utc).isoformat()
    if head_sha:
        out[ACTED_HEADS] = {**(out.get(ACTED_HEADS) or {}), action.kind: head_sha}
    return out


def acted_at_head(rearmed: dict, action: RecoveryAction, head_sha: str | None) -> bool:
    """THE per-head one-shot guard: PR Doctor already injected a fix of this
    action's kind at *head_sha* (``record_attempt`` wrote ``last_action_sha`` and
    consumed an attempt), so it will not act again until a push re-arms the
    target. Pure. *rearmed* is ``apply_rearm``'s output, never the raw row — the
    re-arm is what turns an external push into a fresh budget.

    Shared by the sweep (``_pr_doctor_step``, which skips the target) and the
    Backlog Runner admission gate (``_pr_doctor_pending_products``): a product was
    held "reserved" for a PR PR Doctor had ALREADY updated at that head
    (2026-09-30 audit, D6) because the gate re-derived "will fix" from
    ``plan_recovery`` alone and never asked this question.

    Keyed on (kind, head) through ``ACTED_HEADS`` as well (#2912/#2920): the
    re-armable ``attempts`` alone was not a dedupe — ``apply_rearm`` zeroes it on
    any failure-class change at the SAME head, and the recovery clear wipes
    ``last_action_sha`` when CI goes green without a push (a flaky-shard rerun),
    so a stale red or DIRTY snapshot at an already-handled head re-dispatched
    the identical prompt."""
    if not head_sha:
        return False
    kind = getattr(action, "kind", None)
    if kind and (rearmed.get(ACTED_HEADS) or {}).get(kind) == head_sha:
        return True
    if rearmed.get("last_action_sha") != head_sha:
        return False
    attempts = (rearmed.get("mechanical_attempts", 0) if isinstance(action, Mechanical)
                else rearmed.get("attempts", 0))
    return attempts > 0


def mechanical_retry_due(rearmed: dict, action: RecoveryAction,
                         now: datetime | None = None) -> bool:
    """True when a Mechanical action's per-head dedupe should lift (#3594).

    The earlier attempt finished (mechanical attempts are synchronous) and the PR
    is still in the same failure at the same head ``MECHANICAL_RETRY_AFTER`` later,
    e.g. a ``stuck_enqueue`` re-arm that GitHub dropped again. Retries spend the
    normal ``total_mechanical`` budget, so ``plan_recovery`` still gives up at the
    cap. A missing ``ACTED_AT`` is a pre-#3596 attempt and is due; an unparseable one fails
    closed. Pure."""
    if not isinstance(action, Mechanical):
        return False
    raw = rearmed.get(ACTED_AT)
    if not raw:
        # An attempt recorded before ``last_action_at`` existed (pre-#3596) can
        # never produce one, so failing closed stranded those PRs behind the
        # per-head dedupe for good (#3601). It is older than any cooldown.
        return True
    acted = _parse_ts(raw)
    if acted is None:
        return False
    return (now or datetime.now(timezone.utc)) - acted >= MECHANICAL_RETRY_AFTER


def failed_after(info: PullRequestInfo, since: datetime | None) -> bool:
    """True when a check that EARNED its red completed after *since* (#3592).

    The "new evidence" half of lifting the per-head dedupe once the dispatched
    session has ended: a failure the session already saw (completed before it
    ended) is the #2920 stale-red shape and stays deduped. Rollup aggregators
    (``ci``/``ci-gate``/``lint-and-test``) never count — they turn red because
    their inputs did. Fails CLOSED: no *since* or a check without ``completed_at``
    is never "after". Pure."""
    if since is None:
        return False
    since = since if since.tzinfo else since.replace(tzinfo=timezone.utc)
    return any(
        c.conclusion in _FAILED and normalize_job(c.name) not in ROLLUP_CHECKS
        and (t := _parse_ts(c.completed_at)) is not None and t > since
        for c in info.checks_detail)


def stale_dispatch_reason(kind: str, snapshot: PullRequestInfo,
                          live: PullRequestInfo | None) -> str | None:
    """Why a session fix decided on a cached *snapshot* must not dispatch, judged
    on a *live* read taken immediately before (#2912/#2920) — or None to go ahead.

    * ``"merged"`` / ``"closed"`` — the PR is terminal (#2920 merged green
      between the red snapshot and the dispatch).
    * ``"head_moved"`` — the head is no longer the one the decision was made
      at; the next sweep re-judges the new head on fresh data.
    * ``"resolved"`` — the live PR no longer classifies as *kind*: CI green or
      still pending with nothing proven red, or a conflict that is now
      mergeable (#2912). ``classify`` is the single judge, so the live read is
      held to the exact standard that produced the decision.

    ``live is None`` (the read failed) fails OPEN to the snapshot decision, so a
    GitHub hiccup degrades to the old behaviour — still bounded by the durable
    (kind, head) dedupe in ``acted_at_head``. Pure."""
    if live is None:
        return None
    if target_terminal(live):
        return live.state
    if snapshot.head_sha and live.head_sha and live.head_sha != snapshot.head_sha:
        return "head_moved"
    if kind in ("failing_ci", "merge_conflict", STUCK) and classify(live) != kind:
        return "resolved"
    return None


def repo_in_scope(repo: str, url: str | None, scope) -> bool:
    """Whether a PR belongs to the ``enabled_repos`` *scope* (None/empty = all).

    Matches the mirrored *repo* name, and also the repo named by the PR's own URL
    (#3601). A renamed repository stays mirrored under its OLD name while GitHub
    serves the PR's URL under the NEW one, and the picker only offers the new name,
    so keying on the mirrored name alone meant a selected repo never matched.
    Case-insensitive: GitHub slugs are. Pure."""
    if not scope:
        return True
    wanted = {r.lower() for r in scope if isinstance(r, str)}
    if repo.lower() in wanted:
        return True
    parts = (url or "").split("/")
    # https://github.com/<owner>/<name>/pull/<n>
    if len(parts) >= 5 and parts[2].lower().endswith("github.com") and parts[3] and parts[4]:
        return f"{parts[3]}/{parts[4]}".lower() in wanted
    return False


def target_terminal(info: PullRequestInfo) -> bool:
    return info.state in ("merged", "closed")
