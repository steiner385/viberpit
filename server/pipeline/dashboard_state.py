"""Assemble plotroom-shaped DashboardState JSON from ViberPit pipeline data.

Vocabulary contract: plotroom@5166b52 frontend/src/types.ts. Keys are
camelCase (this is a wire format, not internal state). Fields ViberPit
cannot populate yet (flake, regression, runner-wait, cost, timeline,
mergeEtaSim, workflow-impact) are emitted as honest nulls/False; later
phases fill them in — never fabricate.
"""
from __future__ import annotations

from collections.abc import Sequence

from server.github.merge_queue import QueueEntry
from server.github.pr_status import CheckGroup, CheckRow, PipelinePr, PullRequestInfo
from server.github.deploy_envs import EnvCategory
from server.pipeline.deploy_status import (
    awaiting_categories,
    backlog_from_prs,
    deploy_wait,
    env_categories_present,
)
from server.pipeline.merge_sim import simulate_merge_eta
from server.pipeline.merge_train import MergeTrainState
from server.pipeline.stage import is_required_ci_red, superseded_failures

# Plotroom's default merge-queue batch size (config.example.json). Becomes a
# real setting in Phase 4 (spec §5); a constant until then.
DEFAULT_BATCH_SIZE = 6


def check_view(row: CheckRow, superseded: frozenset[str] = frozenset()) -> dict:
    elapsed = row.duration_seconds
    expected = expected_low = expected_high = None
    if row.status == "COMPLETED":
        expected = elapsed
    elif row.rem_nominal_seconds is not None:
        base = elapsed or 0
        expected = base + row.rem_nominal_seconds
        if row.rem_low_seconds is not None:
            expected_low = base + row.rem_low_seconds
        if row.rem_high_seconds is not None:
            expected_high = base + row.rem_high_seconds
    conclusion = row.conclusion.upper() if row.status == "COMPLETED" and row.conclusion else None
    return {
        "name": row.name, "status": row.status, "conclusion": conclusion,
        "isRequired": row.required, "workflowName": row.workflow,
        "elapsedSeconds": elapsed, "expectedSeconds": expected, "url": None,
        "expectedLowSeconds": expected_low, "expectedHighSeconds": expected_high,
        "waitKind": None, "blockedOn": None, "waitingSeconds": None,
        "expectedRunnerWaitSeconds": None,
        "flakeRatePct": None, "likelyFlake": False,
        "regressed": False, "regression": None,
        # A red a running re-run of its own workflow run replaces (stage.superseded_failures).
        "rerunInProgress": conclusion == "FAILURE" and row.name in superseded,
    }


def _merge_group(pr: PullRequestInfo) -> CheckGroup | None:
    for g in pr.check_groups:
        if g.kind == "merge":
            return g
    return None


def group_failed(pr: PullRequestInfo) -> bool:
    """A check in the PR's merge group earned a red — "Queue group failed".
    Shared with PR Doctor's merge-queue attribution (#3617)."""
    g = _merge_group(pr)
    return bool(g and any(c.conclusion == "failure" for c in g.checks))


_WAIT_STAGE = {"qa": "qa-deploy", "prod": "awaiting-prod", None: "merged"}


def _merged_stage(
    pr: PullRequestInfo,
    timeline: dict | None,
    newest_prod_merged_at: str | None,
    env_categories: set[EnvCategory] | None,
) -> str:
    """Deploy stage of a merged PR, by the SAME rule as the backlog it feeds.

    Deploy-config repos carry qa/prod-live facts via ``timeline`` and read
    ``deploy_wait`` — the rule behind the deploy block's awaitingQa/awaitingProd,
    supersession included. Other repos read ``awaiting_categories`` — the rule
    behind ``deployBacklog``. Either way the Deploying tile and the backlog line
    count one set; before, a superseded PR read awaiting-prod here while the
    block counted it done, and a PR not yet on QA read plain merged.
    """
    if timeline is not None:
        return _WAIT_STAGE[deploy_wait(
            timeline.get("mergedAt"), timeline.get("qaLiveAt"),
            timeline.get("prodLiveAt"), newest_prod_merged_at)]
    if env_categories is None:
        env_categories = env_categories_present([pr])
    awaiting = awaiting_categories(pr, env_categories)
    if "qa" in awaiting:
        return "qa-deploy"
    if "prod" in awaiting:
        return "awaiting-prod"
    return "merged"


def _parked_substate(pr: PullRequestInfo) -> str | None:
    """Why an open PR is parked. CI red outranks a conflict: a red PR that also
    conflicts still needs its CI fixed, and filing it as "conflicting" dropped it
    from the Failed tile and the header's red count. ``is_required_ci_red`` is the
    rule ``derive_open_stage`` parked it by, so an advisory red (UNSTABLE) parked
    for a conflict never reads ci-failed."""
    if pr.is_draft or pr.state == "draft":
        return "draft"
    if is_required_ci_red(pr.checks, pr.merge_state_status or None, pr.in_merge_queue):
        return "ci-failed"
    if pr.mergeable == "CONFLICTING" or pr.merge_state_status == "DIRTY":
        return "conflicting"
    return None


def rerun_supersedes_red(pr: PullRequestInfo) -> bool:
    """Every failed check on the head is being replaced by a running re-run
    (``superseded_failures``): the red is not terminal yet, so the board shows
    "CI retrying" rather than "CI failed". One un-superseded red keeps it failed."""
    failed = {c.name for c in pr.checks_detail if c.conclusion == "failure"}
    return bool(failed) and failed <= superseded_failures(pr.checks_detail)


def stage_result(
    pr: PullRequestInfo,
    timeline: dict | None = None,
    *,
    in_queue: bool | None = None,
    newest_prod_merged_at: str | None = None,
    env_categories: set[EnvCategory] | None = None,
) -> dict:
    """``in_queue`` overrides ``pr.in_merge_queue`` with the queue snapshot the
    lane draws (dashboard_state), so the In queue tile and the lane agree."""
    queued = pr.in_merge_queue if in_queue is None else in_queue
    if pr.merged or pr.state == "merged":
        stage = _merged_stage(pr, timeline, newest_prod_merged_at, env_categories)
        substate = None
    elif queued:
        stage = "queue"
        substate = "group-failed" if group_failed(pr) else None
    else:
        stage = pr.stage or "ready"
        substate = None
        if stage == "parked":
            substate = _parked_substate(pr)
            if substate == "ci-failed" and rerun_supersedes_red(pr):
                stage, substate = "ci", "retrying"
        elif stage == "ready":
            # Armed + BLOCKED + not queued = GitHub silently refused to enqueue
            # (e.g. a shadowed required check). Bucket with "failed" in the UI
            # so the tile signals it needs attention, not idle.
            if (pr.auto_merge_enabled and pr.merge_state_status == "BLOCKED"
                    and not queued):
                substate = "stuck-enqueue"
    rng = (
        [pr.eta_low_seconds, pr.eta_high_seconds]
        if pr.eta_low_seconds is not None and pr.eta_high_seconds is not None
        else None
    )
    overdue = pr.eta_overdue
    if substate == "retrying":
        # The re-run is the only thing that can clear the red, so a re-run past its
        # history's p50 is the row's signal — not buried in the check drill-down.
        head = next((g for g in pr.check_groups if g.kind == "head"), None)
        overdue = overdue or bool(head and any(
            c.overdue and c.status != "COMPLETED" for c in head.checks))
    return {"stage": stage, "substate": substate, "percent": pr.eta_percent,
            "etaSeconds": pr.eta_seconds, "etaRangeSeconds": rng,
            "overdue": overdue,
            # Stale-while-revalidate caption (issue #671): a re-served last-good
            # ETA (fresh fetch failed) so the UI can mark it an estimate.
            "etaStale": pr.eta_stale,
            "etaUpdatedAt": pr.eta_updated_at or None,
            # Queue-only (#3196): the failing/UNMERGEABLE entry ahead that voids
            # this PR's merge-group ETA; set by pr_view, None everywhere else.
            "etaBlockedBy": None}


# QueueEntry states that mean "in a building merge group" when a batch oid exists.
_BUILDING_STATES = frozenset({"AWAITING_CHECKS", "MERGEABLE", "LOCKED", "QUEUED"})


def pr_view(
    p: PipelinePr,
    queue_ahead: int | None = None,
    fixable: bool = False,
    queue_substate: str | None = None,
    merge_eta_sim: dict | None = None,
    timeline: dict | None = None,
    workflow_impact: dict | None = None,
    queue_progress: dict | None = None,
    in_queue: bool | None = None,
    newest_prod_merged_at: str | None = None,
    env_categories: set[EnvCategory] | None = None,
    group_cleared: bool = False,
) -> dict:
    pr = p.pr
    queued = pr.in_merge_queue if in_queue is None else in_queue
    head = next((g for g in pr.check_groups if g.kind == "head"), None)
    merge = _merge_group(pr)
    is_merged = bool(pr.merged or pr.state == "merged")
    # PrTimeline is a merged-PR-only payload field (SPEC §2): emit it verbatim
    # for merged PRs, stay None for open PRs even if a dict was passed. The
    # merged-stage refinement (SPEC §3) also consumes it, so gate both on merge.
    pr_timeline = timeline if (is_merged and timeline is not None) else None
    superseded = superseded_failures(pr.checks_detail)
    stage = stage_result(pr, pr_timeline, in_queue=in_queue,
                         newest_prod_merged_at=newest_prod_merged_at,
                         env_categories=env_categories)
    if group_cleared and stage["substate"] == "group-failed":
        stage["substate"] = None  # #3617: PR Doctor blamed another PR in the group
    # Inject queue substate when stage_result left it None (group-failed wins).
    if queue_substate and stage["stage"] == "queue" and stage["substate"] is None:
        stage["substate"] = queue_substate
    # Queue-stage percent/ETA track the merge-group BUILD, not the head-commit
    # ETA (plotroom classify.ts:117 — queueProgress.percent, never ciProgress).
    # stage_result seeds these from pr.eta_percent, which is the head checks —
    # all green for a queued PR, so ~100%. Replace with the covering group's
    # build progress; a WAITING entry (no building group → queue_progress None)
    # gets nulls, matching queueStage's waiting-line path (no partial bar).
    if stage["stage"] == "queue":
        stage["percent"] = queue_progress["percent"] if queue_progress else None
        blocked_by = queue_progress.get("blockedBy") if queue_progress else None
        # GitHub's estimatedTimeToMerge assumes every group ahead passes; behind
        # a failing/UNMERGEABLE entry that number is fiction (#3196) — drop it
        # and name the blocker instead.
        stage["etaSeconds"] = (
            queue_progress["etaSeconds"] if queue_progress and blocked_by is None else None
        )
        stage["etaBlockedBy"] = blocked_by
        stage["etaRangeSeconds"] = None
        stage["overdue"] = False
        # Queue ETA tracks the merge-group build, not the head-checks ETA the
        # stale cache holds — don't carry a stale caption onto it (issue #671).
        stage["etaStale"] = False
        stage["etaUpdatedAt"] = None
    return {
        "repo": pr.repo, "number": pr.number, "title": pr.title, "url": pr.url,
        "stage": stage,
        "mergeStateStatus": pr.merge_state_status or None,
        "queueAheadCount": queue_ahead,
        "checks": [check_view(c, superseded) for c in head.checks] if head else [],
        "timeline": pr_timeline,
        "touchesWorkflows": bool(pr.touches_workflows),
        # Impact card is computed upstream only for workflow-touching PRs with a
        # known head sha (SPEC §4); None otherwise (honest null, no card).
        "workflowImpact": workflow_impact if pr.touches_workflows else None,
        "groupChecks": [check_view(c) for c in merge.checks] if (merge and queued) else None,
        "mergeEtaSim": merge_eta_sim,
        "costMinutes": None, "costDollars": None, "costDollarsPartial": False,
        # ViberPit extension (spec §6): the authoring session + Fix eligibility.
        "session": (
            {"id": p.session_id, "name": p.session_name, "fixable": fixable}
            if p.session_id else None
        ),
        # A live automation session fixing this PR (PR Doctor), linked by origin_ref:
        # the row reads "being fixed", not idle-red, while it works.
        "fixSession": p.fix_session.to_dict() if p.fix_session else None,
    }


# QueueEntry states excluded from the mergeEtaSim "ahead" reckoning entirely
# (plotroom poller:2469-2472: neither MERGEABLE nor UNMERGEABLE counts).
_SIM_AHEAD_EXCLUDED = frozenset({"MERGEABLE", "UNMERGEABLE"})


def _queue_blocker(entries: Sequence[QueueEntry]) -> QueueEntry | None:
    """The front-most entry whose failure voids every ETA behind it (#3196).

    An UNMERGEABLE entry or one whose merge group is failing will be ejected,
    and every group built on top of it fails and rebuilds — so the per-slot
    ETAs GitHub and the analytic sim report behind it assume a pass that
    cannot happen.
    """
    return min(
        (e for e in entries
         if e.state == "UNMERGEABLE" or e.group_checks == "failing"),
        key=lambda e: e.position or 0, default=None,
    )


def _blocked_by(me: QueueEntry, blocker: QueueEntry | None) -> int | None:
    """``blocker``'s PR number when ``me`` sits strictly behind it, else None.

    A member of the blocker's own (failed) group is not "behind" it — its car
    already reads failed.
    """
    if blocker is None or me.pr_number == blocker.pr_number:
        return None
    if me.batch_head_oid and me.batch_head_oid == blocker.batch_head_oid:
        return None
    if (me.position or 0) <= (blocker.position or 0):
        return None
    return blocker.pr_number


def _waiting_sim(
    me: QueueEntry,
    entries: Sequence[QueueEntry],
    sim_ctx: dict | None,
    blocker: QueueEntry | None = None,
) -> dict | None:
    """mergeEtaSim for one WAITING entry (plotroom poller:2460-2486).

    ``queued_ahead`` = entries at a strictly lower position that are neither
    MERGEABLE nor UNMERGEABLE, minus the ones currently building.
    ``current_train_eta_secs`` = the deepest (max-position) building train
    ahead's etaSeconds, or None when nothing is building ahead. ``deepest``
    resolves the "multiple building groups" ambiguity: SPEC §1 / poller:2473
    sort building-ahead by position descending and take the first, i.e. the
    building train closest in line to ``me``.

    ViberPit extensions (#3196): ``blockedBy`` names a failing/UNMERGEABLE
    entry ahead (the estimate then only holds once it clears), and the p90 is
    floored by the repo's measured enqueue→merge p90 (``history_p90`` in
    ``sim_ctx``) less the time ``me`` has already waited.
    """
    if sim_ctx is None:
        return None
    samples = sim_ctx.get("duration_samples") or []
    if not samples:
        return None
    my_pos = me.position or 0
    ahead = [
        e for e in entries
        if (e.position or 0) < my_pos and e.state not in _SIM_AHEAD_EXCLUDED
    ]
    building = [e for e in ahead if e.batch_head_oid and e.state in _BUILDING_STATES]
    queued_ahead = len(ahead) - len(building)
    deepest = max(building, key=lambda e: e.position or 0, default=None)
    current_train_eta = deepest.eta_seconds if deepest else None
    now_epoch = sim_ctx.get("now_epoch")
    waited = (
        max(0, int(now_epoch) - me.enqueued_at)
        if now_epoch is not None and me.enqueued_at is not None else 0
    )
    sim = simulate_merge_eta(
        queued_ahead=queued_ahead,
        batch_size=DEFAULT_BATCH_SIZE,
        duration_samples=list(samples),
        eject_prob=float(sim_ctx.get("eject_prob") or 0.0),
        current_train_eta_secs=current_train_eta,
        history_p90_secs=sim_ctx.get("history_p90"),
        waited_secs=waited,
    )
    if sim is not None:
        sim["blockedBy"] = _blocked_by(me, blocker)
    return sim


def _presumed_unmergeable_substate(pr) -> str | None:
    """Substate for the front-most UNMERGEABLE queue entry.

    Only a PR GitHub itself reports as conflicting is "unmergeable — needs
    rebase". Inside a merge queue GitHub reports mergeable=UNKNOWN for an
    entry that is simply mid-run (#3778), so absent a DIRTY/CONFLICTING signal
    return None: the row renders as "testing in queue", not a false rebase call.
    """
    if pr.merge_state_status == "DIRTY" or pr.mergeable == "CONFLICTING":
        return "unmergeable"
    return None


def queue_view(
    entries: Sequence[QueueEntry],
    train: MergeTrainState | None,
    sim_ctx: dict | None = None,
) -> dict:
    groups: dict[str, dict] = {}
    waiting: list[dict] = []
    unmergeable: list[int] = []
    blocked: list[int] = []
    conflict_seen = False
    blocker = _queue_blocker(entries)
    for e in sorted(entries, key=lambda e: (e.position is None, e.position or 0)):
        if e.state == "UNMERGEABLE":
            # GitHub marks cascade victims UNMERGEABLE too; without a DIRTY
            # snapshot, presume the front-most is the genuine conflict
            # (plotroom types.ts unmergeableCulprit contract). Note: conflict_seen
            # never resets, so any later UNMERGEABLE entry is classified queueBlocked.
            (blocked if conflict_seen else unmergeable).append(e.pr_number)
            conflict_seen = True
        elif e.batch_head_oid and e.state in _BUILDING_STATES:
            g = groups.setdefault(e.batch_head_oid, {
                "oid": e.batch_head_oid, "prNumbers": [],
                "percent": None, "etaSeconds": None, "failed": False,
                "blockedBy": _blocked_by(e, blocker),
            })
            g["prNumbers"].append(e.pr_number)
            if e.checks_total and e.checks_done is not None:
                # Assumes all entries sharing a batch_head_oid carry identical rollup
                # values from GitHub; last entry in position order updates the group.
                g["percent"] = round(100 * e.checks_done / e.checks_total)
            if e.eta_seconds is not None:
                g["etaSeconds"] = e.eta_seconds
            if e.group_checks == "failing":
                g["failed"] = True
        else:
            waiting.append({"prNumber": e.pr_number, "position": e.position or 0,
                            "sim": _waiting_sim(e, entries, sim_ctx, blocker)})
    return {
        "groups": list(groups.values()), "waiting": waiting,
        "unmergeable": unmergeable, "queueBlocked": blocked,
        "unmergeableCulprit": unmergeable[0] if unmergeable else None,
        "batchSize": DEFAULT_BATCH_SIZE,
        "depth": train.depth if train else len(entries),
        "trainsPerHour": train.trains_per_hour if train else None,
        "batchSuccessRatePct": train.batch_success_pct if train else None,
        "ejects24h": train.ejects_24h if train else 0,
    }


def _fixable(pr: PullRequestInfo) -> bool:
    return pr.checks == "failing" and pr.state in ("open", "draft")


def dashboard_state(
    prs_by_repo: dict[str, list[PipelinePr]],
    queues: dict[str, list[QueueEntry]],
    trains: dict[str, MergeTrainState],
    has_deploy: dict[str, bool],
    generated_at: str,
    sim_ctx: dict[str, dict] | None = None,
    deploy_ctx: dict[str, dict] | None = None,
    timeline_ctx: dict[str, dict[int, dict]] | None = None,
    workflow_impact_ctx: dict[str, dict[int, dict]] | None = None,
    lane_health_ctx: dict[str, dict] | None = None,
    queue_cleared_ctx: dict[str, set[int]] | None = None,
) -> dict:
    """``queue_cleared_ctx``: per repo, queued PRs PR Doctor attributed a failed
    merge group AWAY from (#3617) — innocent bystanders of another PR's break,
    so they never read "Queue group failed"."""
    deploy_ctx = deploy_ctx or {}
    timeline_ctx = timeline_ctx or {}
    workflow_impact_ctx = workflow_impact_ctx or {}
    lane_health_ctx = lane_health_ctx or {}
    repos = []
    for repo in sorted(prs_by_repo):
        entries = queues.get(repo, [])
        repo_timelines = timeline_ctx.get(repo, {})
        repo_impacts = workflow_impact_ctx.get(repo, {})
        pos = {e.pr_number: e.position for e in entries}
        repo_sim_ctx = (sim_ctx or {}).get(repo)
        # Compute queue_view once per repo; reuse for the queue value and per-PR
        # substate lookup (avoids calling queue_view N times, once per PR).
        # PRs GitHub says are queued (mergeQueueEntry on the PR record) that the
        # queue snapshot does not hold yet — the two are polled separately, so a
        # just-enqueued PR shows up in one before the other. The lane draws the
        # snapshot and the In queue tile counts stages: join them by adding these
        # to the waiting line (behind every snapshot entry, position unknown) so
        # tile and lane count one set of PRs.
        unseen = [
            p.pr.number for p in prs_by_repo[repo]
            if p.pr.in_merge_queue and p.pr.number not in pos
            and not (p.pr.merged or p.pr.state in ("merged", "closed"))
        ]
        qv = (queue_view(entries, trains.get(repo), sim_ctx=repo_sim_ctx)
              if entries or unseen else None)
        if qv is not None:
            qv["waiting"].extend({"prNumber": n, "position": None, "sim": None} for n in unseen)
        in_queue = set(pos) | set(unseen)
        # The supersession cut and tracked env categories, once per repo, so each
        # merged PR's deploy stage reads the same rule as the backlog it feeds.
        newest_prod_at = (deploy_ctx.get(repo) or {}).get("newestProdMergedAt")
        env_cats = env_categories_present([p.pr for p in prs_by_repo[repo]])
        unmergeable_set: set[int] = set(qv["unmergeable"]) if qv else set()
        blocked_set: set[int] = set(qv["queueBlocked"]) if qv else set()
        # Waiting entries carry the mergeEtaSim; the same sim lands on the
        # matching pr_view (waiting queue PRs only).
        sim_by_pr: dict[int, dict] = (
            {w["prNumber"]: w["sim"] for w in qv["waiting"] if w["sim"] is not None}
            if qv else {}
        )
        # Merge-group build progress per queued PR (plotroom queueStage own-group
        # path): every member of a building group rides that group's percent/ETA.
        # Absent for waiting entries → the queue stage falls back to null percent.
        group_progress_by_pr: dict[int, dict] = (
            {n: g for g in qv["groups"] for n in g["prNumbers"]} if qv else {}
        )
        cleared = (queue_cleared_ctx or {}).get(repo) or set()
        prs = []
        for p in prs_by_repo[repo]:
            position = pos.get(p.pr.number)
            own_group = group_progress_by_pr.get(p.pr.number)
            innocent = p.pr.number in cleared
            # A PR on the lane's red "✗ failing" car (queue snapshot) is
            # group-failed even when its own merge-check group is absent or
            # lags — otherwise the Failed tile undercounts the lane.
            qs: str | None = (
                # #3617: blamed on another PR — waiting behind it, not failed.
                "queue-blocked" if innocent
                else "group-failed" if own_group and own_group["failed"]
                else _presumed_unmergeable_substate(p.pr)
                if p.pr.number in unmergeable_set
                else "queue-blocked" if p.pr.number in blocked_set
                else None
            )
            prs.append(pr_view(
                p,
                queue_ahead=(position - 1) if position is not None else None,
                fixable=_fixable(p.pr),
                queue_substate=qs,
                merge_eta_sim=sim_by_pr.get(p.pr.number),
                timeline=repo_timelines.get(p.pr.number),
                workflow_impact=repo_impacts.get(p.pr.number),
                queue_progress=own_group,
                in_queue=p.pr.number in in_queue,
                newest_prod_merged_at=newest_prod_at,
                env_categories=env_cats,
                group_cleared=innocent,
            ))
        repo_deploy = deploy_ctx.get(repo)
        entry = {
            # Deploy-config presence (deploy_ctx) drives hasDeploy — config wins
            # over the stage-model derivation; other repos keep the derivation.
            "repo": repo,
            "hasDeploy": True if repo_deploy is not None else has_deploy.get(repo, False),
            "prs": prs,
            "queue": qv,
        }
        if repo_deploy is not None:
            entry["deploy"] = repo_deploy
        # Main-lane verdict (server/pipeline/lane_health.py): the deploy controller's
        # for its own repo, the GitHub-read default-branch tip for the rest (#3733).
        # A repo with neither omits the key so the lane makes no fabricated claim.
        lane_health = lane_health_ctx.get(repo)
        if lane_health is not None:
            entry["laneHealth"] = lane_health
        # Per-repo qa/prod/admin backlog from GitHub-Deployments data (SPEC —
        # flat 3-way). Independent of deploy-config: derived from the merged PRs'
        # deployed_envs already in this frame. Absent when the repo has no
        # classifiable deploy env (no backlog line).
        backlog = backlog_from_prs([p.pr for p in prs_by_repo[repo]])
        if backlog is not None:
            entry["deployBacklog"] = backlog
        repos.append(entry)
    return {"generatedAt": generated_at, "staleSince": None, "repos": repos}
