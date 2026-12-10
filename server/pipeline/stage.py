"""Open-stage classifier: maps ViberPit's PR fields to the Plotroom stage vocabulary.

This is a first-cut approximation using the rollup-based checks field (not per-check
required-prefix machinery). It covers open-stage PRs only (merged/queue/deploy are
handled in later slices).

Plotroom reference: server/estimator/classify.ts (open-stage branch):
  isDraft → parked/draft
  required check COMPLETED with real failure → parked/ci-failed
  required check not COMPLETED → ci
  mergeStateStatus == DIRTY → parked/conflicting
  else → ready

1a approximation (rollup-based, no per-check required-prefix):
  is_draft → parked
  checks == failing → parked
  checks == pending → ci
  else (passing/none): merge_state_status == DIRTY → parked; else → ready

Plotroom reference: server/estimator/classify.ts (merged branch):
  pr.mergedAt → ageDays = (now - mergedAt) / 86400000
  ageDays > retentionDays → null (off the board)
  !deploy.hasDeploy → 'merged'
  (deploy stages qa-deploy/awaiting-prod/prod are out of scope, slice 1d)
"""
from __future__ import annotations

from datetime import datetime, timezone


_OPEN_STAGES = frozenset({"ci", "ready", "parked"})


def is_required_ci_red(
    checks: str, merge_state_status: str | None, in_merge_queue: bool = False
) -> bool:
    """True when the PR's CI is red in a way that blocks its merge.

    ``checks`` is GitHub's raw statusCheckRollup, which reads FAILURE when ANY check
    fails, required or not. ``merge_state_status`` UNSTABLE is GitHub's own verdict
    that every required check passed and the branch is mergeable despite a red
    non-required one (e2e, the advisory Python 3.14 run), so auto-merge will still
    land it (#3039). Anything else, including an unknown status, keeps the rollup's
    word: a red the merge state cannot clear is treated as red.

    A PR in the merge queue is the exception to that: GitHub only enqueues once every
    required check passed, and reports its mergeStateStatus as UNKNOWN while queued,
    so the UNSTABLE signal is gone. Any red left on its head is advisory (#3494).

    THE rule; PR Doctor, the completion bar and the pipeline board all read it.
    """
    if in_merge_queue:
        return False
    return checks == "failing" and merge_state_status != "UNSTABLE"


def superseded_failures(checks_detail) -> frozenset[str]:
    """Names of the failed checks a running re-run of their own workflow run replaces.

    "Re-run failed jobs" keeps the run id and bumps ``runAttempt``, but GitHub only
    creates a new check run for a job once it starts: a gate job (``ci``) that
    ``needs`` the re-run job keeps its previous attempt's FAILURE in the rollup until
    then, so the PR reads plainly red for the whole re-run (cairnea/KinDash#22707,
    2026-12-10: 33 min). A failure is superseded when its run is on attempt >= 2 and
    a check of that same run started after the failure completed and is still
    running. Attempt 1 never qualifies — there a job starting after an early red is
    the same attempt carrying on, and the red is final.
    """
    reruns: dict[int, list[str]] = {}
    for c in checks_detail:
        if (c.conclusion == "pending" and c.run_id is not None and c.started_at
                and (c.run_attempt or 1) > 1):
            reruns.setdefault(c.run_id, []).append(c.started_at)
    if not reruns:
        return frozenset()
    # ISO-8601 UTC "Z" strings from one API compare correctly as strings.
    return frozenset(
        c.name for c in checks_detail
        if c.conclusion == "failure" and c.run_id in reruns and c.completed_at
        and any(started > c.completed_at for started in reruns[c.run_id]))


def derive_open_stage(
    checks: str,
    merge_state_status: str | None,
    is_draft: bool,
    in_merge_queue: bool = False,
) -> str:
    """Return the open-stage string for a non-merged, non-queue PR.

    Args:
        checks: ViberPit rollup — one of 'passing' | 'failing' | 'pending' | 'none'
        merge_state_status: GitHub mergeStateStatus string or None
        is_draft: True when the PR is in draft state
        in_merge_queue: True when the PR holds a merge-queue entry

    Returns:
        'parked' | 'ci' | 'ready'
    """
    if is_draft:
        return "parked"
    if is_required_ci_red(checks, merge_state_status, in_merge_queue):
        return "parked"
    if checks == "pending":
        return "ci"
    # checks == 'passing' or 'none', or 'failing' only on non-required checks
    if merge_state_status == "DIRTY":
        return "parked"
    return "ready"


def derive_merged_stage(
    merged_at: str | None,
    now: datetime,
    retention_days: int = 7,
    has_deploy: bool = False,
) -> str | None:
    """Return the stage for a merged PR, or None if off-board / not merged.

    Args:
        merged_at: ISO-8601 timestamp string when the PR was merged, or None.
        now: current UTC datetime (timezone-aware).
        retention_days: how many days after merge a PR stays on the board.
        has_deploy: True when the repo has deploy environments configured.
            For repos without deploy envs (the common case), merged PRs remain
            at 'merged'. Deploy stages (qa-deploy/awaiting-prod/prod) are not
            implemented here — see slice 1d.

    Returns:
        'merged' | None (off-board or not merged)
    """
    if merged_at is None:
        return None
    # Parse ISO-8601; handle trailing Z (Python < 3.11 doesn't parse 'Z' directly)
    ts = merged_at.replace("Z", "+00:00")
    try:
        merged_dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    # Ensure both sides are timezone-aware for subtraction
    if merged_dt.tzinfo is None:
        merged_dt = merged_dt.replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    age_days = (now - merged_dt).total_seconds() / 86400.0
    if age_days > retention_days:
        return None  # off the board
    if not has_deploy:
        return "merged"
    # TODO slice 1d: deploy stages (qa-deploy / awaiting-prod / prod)
    return None


def derive_queue_stage(
    *,
    queue_state: str | None = None,
    merge_state_status: str | None = None,
    group_failed: bool = False,
    unmergeable: bool = False,
) -> tuple[str, str | None]:
    """Return ``(stage, substate)`` for a PR sitting in the merge queue.

    Faithful port of classify.ts's ``pr.queue`` branch:
      - UNMERGEABLE (the queue-entry's own ``unmergeable`` signal OR entry
        ``state == 'UNMERGEABLE'``) → facing ejection. Split on the PR's OWN
        mergeStateStatus: ``DIRTY`` (genuine base conflict) → ``unmergeable``;
        anything else (a cascade victim poisoned by a conflicting entry ahead) →
        ``queue-blocked``.
      - the merge-group build failed → ``group-failed``.
      - otherwise progressing normally → no substate.

    NOTE: not live-parity-gated on the current oracle repo — it has no GitHub merge
    queue, so no ``queue``-stage PRs exist to compare against. This is a unit-tested
    faithful port; parity is deferred to a merge-queue-configured repo (slice 1b caveat).
    """
    if unmergeable or queue_state == "UNMERGEABLE":
        return "queue", ("unmergeable" if merge_state_status == "DIRTY" else "queue-blocked")
    if group_failed:
        return "queue", "group-failed"
    return "queue", None
