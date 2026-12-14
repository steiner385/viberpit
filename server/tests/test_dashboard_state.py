"""Plotroom DashboardState mapping — pure-function unit tests.

Field vocabulary mirrors plotroom@5166b52 frontend/src/types.ts (PrView,
StageResult, CheckView). Phase-1 fields ViberPit can't populate yet are
emitted as honest nulls/False — never fabricated.
"""
from dataclasses import replace

from server.github.merge_queue import QueueEntry
from server.github.pr_status import (
    CheckDetail, CheckGroup, CheckRow, FixSession, PipelinePr, PullRequestInfo)
from server.pipeline.dashboard_state import check_view, dashboard_state, pr_view, queue_view, stage_result
from server.pipeline.merge_train import MergeTrainState, TrainBuild


def _row(**kw) -> CheckRow:
    base: dict = dict(name="test/unit", workflow="CI", status="COMPLETED",
                conclusion="success", duration_seconds=120, required=True,
                overdue=False, rem_low_seconds=None, rem_nominal_seconds=None,
                rem_high_seconds=None)
    base.update(kw)
    return CheckRow(**base)


def _pr(**kw) -> PullRequestInfo:
    base: dict = dict(number=7, url="https://github.com/o/r/pull/7", state="open",
                checks="pending", title="t", stage="ci", repo="o/r")
    base.update(kw)
    return PullRequestInfo(**base)


def test_check_view_completed_success():
    v = check_view(_row())
    assert v == {
        "name": "test/unit", "status": "COMPLETED", "conclusion": "SUCCESS",
        "isRequired": True, "workflowName": "CI",
        "elapsedSeconds": 120, "expectedSeconds": 120, "url": None,
        "expectedLowSeconds": None, "expectedHighSeconds": None,
        "waitKind": None, "blockedOn": None, "waitingSeconds": None,
        "expectedRunnerWaitSeconds": None,
        "flakeRatePct": None, "likelyFlake": False,
        "regressed": False, "regression": None, "rerunInProgress": False,
    }


def test_check_view_in_progress_projects_expected_from_remaining():
    v = check_view(_row(status="IN_PROGRESS", conclusion="pending",
                        duration_seconds=60, rem_low_seconds=10,
                        rem_nominal_seconds=30, rem_high_seconds=90))
    assert v["conclusion"] is None            # not COMPLETED → no conclusion
    assert v["elapsedSeconds"] == 60
    assert v["expectedSeconds"] == 90         # elapsed + rem_nominal
    assert v["expectedLowSeconds"] == 70      # elapsed + rem_low
    assert v["expectedHighSeconds"] == 150    # elapsed + rem_high


def test_stage_result_open_ci():
    s = stage_result(_pr(eta_seconds=300, eta_percent=40, eta_overdue=False,
                         eta_low_seconds=200, eta_high_seconds=500))
    assert s == {"stage": "ci", "substate": None, "percent": 40,
                 "etaSeconds": 300, "etaRangeSeconds": [200, 500],
                 "overdue": False, "etaStale": False, "etaUpdatedAt": None,
                 "etaBlockedBy": None}


def test_stage_result_parked_substates():
    assert stage_result(_pr(stage="parked", state="draft", is_draft=True))["substate"] == "draft"
    assert stage_result(_pr(stage="parked", mergeable="CONFLICTING"))["substate"] == "conflicting"
    assert stage_result(_pr(stage="parked", checks="failing"))["substate"] == "ci-failed"
    assert stage_result(_pr(stage="parked"))["substate"] is None


def test_stage_result_stuck_enqueue_substate():
    # Armed + BLOCKED + not in queue → ready/stuck-enqueue (surfaces in Failed tile).
    s = stage_result(_pr(stage="ready", checks="passing", merge_state_status="BLOCKED",
                         auto_merge_enabled=True, in_merge_queue=False))
    assert s["stage"] == "ready" and s["substate"] == "stuck-enqueue"
    # Armed + in queue already → no stuck-enqueue substate.
    ok = stage_result(_pr(stage="ready", checks="passing", merge_state_status="BLOCKED",
                          auto_merge_enabled=True, in_merge_queue=True))
    assert ok["substate"] is None
    # Not armed → no stuck-enqueue substate.
    unarmed = stage_result(_pr(stage="ready", checks="passing", merge_state_status="BLOCKED",
                               auto_merge_enabled=False, in_merge_queue=False))
    assert unarmed["substate"] is None


def test_stage_result_queue_from_merge_queue_flag():
    ok = stage_result(_pr(in_merge_queue=True))
    assert ok["stage"] == "queue" and ok["substate"] is None
    failing_group = CheckGroup(kind="merge", checks=(_row(conclusion="failure"),),
                               total_seconds=0, cost_usd=None)
    bad = stage_result(_pr(in_merge_queue=True, check_groups=(failing_group,)))
    assert bad["substate"] == "group-failed"


def test_stage_result_merged_and_awaiting_prod():
    assert stage_result(_pr(state="merged", merged=True, deployed=True))["stage"] == "merged"
    # Live on QA, not prod, in a repo tracked in both → awaiting-prod (the
    # deployBacklog rule: tracked categories the PR is not live in yet).
    s = stage_result(_pr(state="merged", merged=True, deployed=False,
                         deployed_envs=("qa",)), env_categories={"qa", "prod"})
    assert s["stage"] == "awaiting-prod"
    # Live nowhere yet in a QA-tracked repo → qa-deploy, which the backlog line
    # counts as awaiting QA (it used to read plain merged — "Merged / other").
    s = stage_result(_pr(state="merged", merged=True, deployed=False),
                     env_categories={"qa", "prod"})
    assert s["stage"] == "qa-deploy"
    # merged, no deploy pipeline at all → plain merged
    assert stage_result(_pr(state="merged", merged=True))["stage"] == "merged"


def _entry(**kw) -> QueueEntry:
    base: dict = dict(pr_number=1, position=1, state="AWAITING_CHECKS",
                enqueued_at=None, batch_head_oid=None, group_checks=None,
                checks_total=None, checks_done=None, eta_seconds=None)
    base.update(kw)
    return QueueEntry(**base)


def test_pr_view_shape_and_session_extension():
    p = PipelinePr(pr=_pr(checks="failing", state="open"), session_id="s1",
                   session_name="fix-auth")
    v = pr_view(p, queue_ahead=None, fixable=True)
    assert v["repo"] == "o/r" and v["number"] == 7
    assert v["stage"]["stage"] == "ci"
    assert v["session"] == {"id": "s1", "name": "fix-auth", "fixable": True}
    assert v["mergeEtaSim"] is None and v["timeline"] is None
    assert v["groupChecks"] is None and v["queueAheadCount"] is None
    p2 = PipelinePr(pr=_pr())
    assert pr_view(p2)["session"] is None


def test_queue_view_groups_waiting_and_cascade():
    entries = [
        _entry(pr_number=10, position=1, batch_head_oid="abc",
               checks_total=4, checks_done=2, eta_seconds=120, group_checks="pending"),
        _entry(pr_number=11, position=2, batch_head_oid="abc"),
        _entry(pr_number=12, position=3, state="UNMERGEABLE"),
        _entry(pr_number=13, position=4, state="UNMERGEABLE"),
        _entry(pr_number=14, position=5, state="QUEUED"),
    ]
    q = queue_view(entries, None)
    assert q["groups"] == [{"oid": "abc", "prNumbers": [10, 11], "percent": 50,
                            "etaSeconds": 120, "failed": False, "blockedBy": None}]
    assert q["waiting"] == [{"prNumber": 14, "position": 5, "sim": None}]
    assert q["unmergeable"] == [12]          # lowest-position genuine conflict
    assert q["queueBlocked"] == [13]         # cascade victim behind it
    assert q["unmergeableCulprit"] == 12
    assert q["batchSize"] == 6 and q["depth"] == 5


def test_queue_view_second_conflict_after_gap_is_still_blocked():
    entries = [
        _entry(pr_number=12, position=1, state="UNMERGEABLE"),
        _entry(pr_number=13, position=2),  # AWAITING_CHECKS gap (no oid → waiting)
        _entry(pr_number=14, position=3, state="UNMERGEABLE"),
    ]
    q = queue_view(entries, None)
    assert q["unmergeable"] == [12]
    assert q["queueBlocked"] == [14]
    assert q["unmergeableCulprit"] == 12


def test_queue_view_failed_group_and_train_ops():
    entries = [_entry(pr_number=10, position=1, batch_head_oid="abc",
                      group_checks="failing")]
    train = MergeTrainState(repo="o/r", depth=1, trains_per_hour=2.5,
                            batch_success_pct=80.0, ejects_24h=3,
                            oldest_wait_seconds=600, failing=(10,),
                            building=TrainBuild(10, 50, 60), blocked=(),
                            awaiting_qa=0, awaiting_prod=0, merges_next=None)
    q = queue_view(entries, train)
    assert q["groups"][0]["failed"] is True
    assert q["trainsPerHour"] == 2.5 and q["batchSuccessRatePct"] == 80.0
    assert q["ejects24h"] == 3


def test_dashboard_state_assembly_sets_queue_ahead():
    prs = {"o/r": [PipelinePr(pr=_pr(number=14, in_merge_queue=True))]}
    queues = {"o/r": [_entry(pr_number=14, position=3, state="QUEUED")]}
    st = dashboard_state(prs, queues, {}, {"o/r": False},
                         generated_at="2026-07-12T00:00:00Z")
    repo = st["repos"][0]
    assert st["generatedAt"] == "2026-07-12T00:00:00Z" and st["staleSince"] is None
    assert repo["repo"] == "o/r" and repo["hasDeploy"] is False
    assert repo["prs"][0]["queueAheadCount"] == 2      # position - 1
    assert repo["queue"]["depth"] == 1
    # No snapshot entries, but the PR record says queued → the lane gains a
    # waiting entry for it, so the In queue tile never counts a PR the lane hides.
    st2 = dashboard_state(prs, {}, {}, {"o/r": False}, generated_at="x")
    assert st2["repos"][0]["queue"]["waiting"] == [
        {"prNumber": 14, "position": None, "sim": None}]
    assert st2["repos"][0]["prs"][0]["stage"]["stage"] == "queue"
    # repo with no queued PRs at all → queue is null (QueueTrain renders nothing)
    idle = {"o/r": [PipelinePr(pr=_pr(number=14))]}
    st3 = dashboard_state(idle, {}, {}, {"o/r": False}, generated_at="x")
    assert st3["repos"][0]["queue"] is None


def test_dashboard_state_injects_queue_substates():
    prs = {"o/r": [PipelinePr(pr=_pr(number=12, in_merge_queue=True, merge_state_status="DIRTY")),
                   PipelinePr(pr=_pr(number=13, in_merge_queue=True))]}
    queues = {"o/r": [_entry(pr_number=12, position=1, state="UNMERGEABLE"),
                      _entry(pr_number=13, position=2, state="UNMERGEABLE")]}
    st = dashboard_state(prs, queues, {}, {"o/r": False}, generated_at="x")
    by_num = {p["number"]: p for p in st["repos"][0]["prs"]}
    assert by_num[12]["stage"]["substate"] == "unmergeable"
    assert by_num[13]["stage"]["substate"] == "queue-blocked"


def test_dashboard_state_group_failed_wins_over_queue_substate():
    # group-failed (from stage_result) must not be clobbered by injection
    failing_group = CheckGroup(kind="merge", checks=(_row(conclusion="failure"),),
                               total_seconds=0, cost_usd=None)
    prs = {"o/r": [PipelinePr(pr=_pr(number=12, in_merge_queue=True,
                                     check_groups=(failing_group,)))]}
    queues = {"o/r": [_entry(pr_number=12, position=1, state="UNMERGEABLE")]}
    st = dashboard_state(prs, queues, {}, {"o/r": False}, generated_at="x")
    assert st["repos"][0]["prs"][0]["stage"]["substate"] == "group-failed"


def _failed_buckets(st: dict) -> dict[int, str]:
    """PR number → failed-class substate, as the web Failed tile buckets them
    (web/src/pipeline/StatusStrip.tsx bucketPr)."""
    failed = {("parked", "ci-failed"), ("queue", "group-failed"),
              ("ready", "stuck-enqueue")}
    return {p["number"]: p["stage"]["substate"] for p in st["repos"][0]["prs"]
            if (p["stage"]["stage"], p["stage"]["substate"]) in failed}


def test_dashboard_state_queue_failed_group_members_are_group_failed():
    # The lane's red "✗ failing" car comes from the queue snapshot
    # (QueueEntry.group_checks); the PR's own merge-check group may be absent
    # or lag. Every PR on a failing car must read group-failed, or the Failed
    # tile undercounts the lane.
    prs = {"o/r": [PipelinePr(pr=_pr(number=n, in_merge_queue=True))
                   for n in (10, 11, 12)]}
    queues = {"o/r": [
        _entry(pr_number=10, position=1, batch_head_oid="a", group_checks="failing"),
        _entry(pr_number=11, position=2, batch_head_oid="a", group_checks="failing"),
        _entry(pr_number=12, position=3, batch_head_oid="b", group_checks="pending"),
    ]}
    st = dashboard_state(prs, queues, {}, {"o/r": False}, generated_at="x")
    lane_failing = {n for g in st["repos"][0]["queue"]["groups"] if g["failed"]
                    for n in g["prNumbers"]}
    assert lane_failing == {10, 11}
    assert _failed_buckets(st) == {10: "group-failed", 11: "group-failed"}


def test_dashboard_state_failed_count_is_union_of_ci_and_queue_failures():
    # CI-failed (parked), queue-failed via the snapshot only, and an overlap PR
    # flagged by BOTH its merge checks and the snapshot: each counted once.
    failing_merge = CheckGroup(kind="merge", checks=(_row(conclusion="failure"),),
                               total_seconds=0, cost_usd=None)
    prs = {"o/r": [
        PipelinePr(pr=_pr(number=1, stage="parked", checks="failing")),
        PipelinePr(pr=_pr(number=2, stage="parked", checks="failing")),
        PipelinePr(pr=_pr(number=3, in_merge_queue=True, check_groups=(failing_merge,))),
        PipelinePr(pr=_pr(number=4, in_merge_queue=True)),
        PipelinePr(pr=_pr(number=5, in_merge_queue=True)),
    ]}
    queues = {"o/r": [
        _entry(pr_number=3, position=1, batch_head_oid="a", group_checks="failing"),
        _entry(pr_number=4, position=2, batch_head_oid="a", group_checks="failing"),
        _entry(pr_number=5, position=3, batch_head_oid="b", group_checks="failing"),
    ]}
    st = dashboard_state(prs, queues, {}, {"o/r": False}, generated_at="x")
    assert _failed_buckets(st) == {1: "ci-failed", 2: "ci-failed", 3: "group-failed",
                                   4: "group-failed", 5: "group-failed"}


def test_dashboard_state_failed_group_behind_unmergeable_is_group_failed():
    # A failing group behind a conflict still reads group-failed (its own red car).
    prs = {"o/r": [PipelinePr(pr=_pr(number=n, in_merge_queue=True, merge_state_status="DIRTY")) for n in (1, 2)]}
    queues = {"o/r": [
        _entry(pr_number=1, position=1, state="UNMERGEABLE"),
        _entry(pr_number=2, position=2, batch_head_oid="a", group_checks="failing"),
    ]}
    st = dashboard_state(prs, queues, {}, {"o/r": False}, generated_at="x")
    by_num = {p["number"]: p["stage"]["substate"] for p in st["repos"][0]["prs"]}
    assert by_num == {1: "unmergeable", 2: "group-failed"}


def test_dashboard_state_queue_percent_tracks_group_build_not_head_eta():
    # A queued PR's head checks are all green so its head ETA is ~100% — but the
    # queue-stage bar must track the merge-group BUILD, not the head commit
    # (plotroom classify.ts:117, queueProgress.percent). Group is 2/4 = 50%.
    prs = {"o/r": [PipelinePr(pr=_pr(number=10, in_merge_queue=True,
                                     eta_percent=100, eta_seconds=0,
                                     eta_low_seconds=0, eta_high_seconds=0))]}
    queues = {"o/r": [_entry(pr_number=10, position=1, batch_head_oid="abc",
                             checks_total=4, checks_done=2, eta_seconds=120,
                             group_checks="pending")]}
    st = dashboard_state(prs, queues, {}, {"o/r": False}, generated_at="x")
    stage = st["repos"][0]["prs"][0]["stage"]
    assert stage["stage"] == "queue"
    assert stage["percent"] == 50            # group build, NOT head 100
    assert stage["etaSeconds"] == 120        # group ETA, NOT head 0
    assert stage["etaRangeSeconds"] is None  # head range must not leak


def test_dashboard_state_waiting_queue_pr_has_null_percent():
    # A WAITING queued PR isn't in any building group → no partial bar
    # (queueStage waiting-line path returns percent null; head ETA stays out).
    prs = {"o/r": [PipelinePr(pr=_pr(number=14, in_merge_queue=True,
                                     eta_percent=100, eta_seconds=90))]}
    queues = {"o/r": [_entry(pr_number=14, position=3, state="QUEUED")]}
    st = dashboard_state(prs, queues, {}, {"o/r": False}, generated_at="x")
    stage = st["repos"][0]["prs"][0]["stage"]
    assert stage["stage"] == "queue"
    assert stage["percent"] is None
    assert stage["etaSeconds"] is None


# --- mergeEtaSim wiring (Task 3) -------------------------------------------


def _sim_ctx(**kw) -> dict:
    base: dict = dict(duration_samples=[600], eject_prob=0.0)
    base.update(kw)
    return base


def test_queue_view_sim_attaches_to_waiting_entry():
    # A lone waiting entry, no building train ahead => trains=1, base ETA 0.
    entries = [_entry(pr_number=14, position=1, state="QUEUED")]
    q = queue_view(entries, None, sim_ctx=_sim_ctx())
    assert q["waiting"] == [{
        "prNumber": 14, "position": 1,
        "sim": {"p50Secs": 600, "p90Secs": 600, "historyP90Secs": None,
                "trainsAhead": 0, "assumesEjects": False, "blockedBy": None},
    }]


def test_queue_view_sim_none_without_ctx():
    entries = [_entry(pr_number=14, position=1, state="QUEUED")]
    assert queue_view(entries, None)["waiting"][0]["sim"] is None


def test_queue_view_sim_none_without_samples():
    entries = [_entry(pr_number=14, position=1, state="QUEUED")]
    q = queue_view(entries, None, sim_ctx=_sim_ctx(duration_samples=[]))
    assert q["waiting"][0]["sim"] is None


def test_queue_view_sim_counts_queued_ahead_and_building_train_eta():
    # A building group at position 1 (its etaSeconds is the currentTrainEta),
    # a queued waiting entry at position 2, and my waiting entry at position 3.
    entries = [
        _entry(pr_number=10, position=1, batch_head_oid="abc",
               state="AWAITING_CHECKS", eta_seconds=120),
        _entry(pr_number=11, position=2, state="QUEUED"),
        _entry(pr_number=12, position=3, state="QUEUED"),
    ]
    q = queue_view(entries, None, sim_ctx=_sim_ctx())
    sims = {w["prNumber"]: w["sim"] for w in q["waiting"]}
    # PR 12: ahead = {10(building), 11(queued)}; building=1 => queuedAhead=1;
    # trains = ceil(2/6) = 1; deepest building eta 120 => base 120.
    assert sims[12]["p50Secs"] == 720          # 120 + 1 * 600
    assert sims[12]["trainsAhead"] == 1        # trains(1) - 1 + 1 (building ahead)
    # PR 11: ahead = {10(building)}; building=1 => queuedAhead=0; base 120.
    assert sims[11]["p50Secs"] == 720
    assert sims[11]["trainsAhead"] == 1


def test_queue_view_sim_excludes_mergeable_unmergeable_from_queued_ahead():
    # UNMERGEABLE + MERGEABLE ahead must not inflate queuedAhead.
    entries = [
        _entry(pr_number=9, position=1, state="UNMERGEABLE"),
        _entry(pr_number=10, position=2, state="MERGEABLE", batch_head_oid="abc"),
        _entry(pr_number=11, position=3, state="QUEUED"),
        _entry(pr_number=12, position=4, state="QUEUED"),
    ]
    q = queue_view(entries, None, sim_ctx=_sim_ctx())
    sims = {w["prNumber"]: w["sim"] for w in q["waiting"]}
    # PR 12: ahead excludes 9 (UNMERGEABLE) + 10 (MERGEABLE); only 11 counts
    # => queuedAhead=1, no building train => base 0, trains=ceil(2/6)=1.
    assert sims[12]["p50Secs"] == 600
    assert sims[12]["trainsAhead"] == 0


def test_dashboard_state_threads_sim_to_queue_and_pr_view():
    prs = {"o/r": [PipelinePr(pr=_pr(number=14, in_merge_queue=True))]}
    queues = {"o/r": [_entry(pr_number=14, position=1, state="QUEUED")]}
    sim_ctx = {"o/r": {"duration_samples": [600], "eject_prob": 0.0}}
    st = dashboard_state(prs, queues, {}, {"o/r": False},
                         generated_at="x", sim_ctx=sim_ctx)
    repo = st["repos"][0]
    waiting_sim = repo["queue"]["waiting"][0]["sim"]
    assert waiting_sim == {"p50Secs": 600, "p90Secs": 600, "historyP90Secs": None,
                           "trainsAhead": 0, "assumesEjects": False,
                           "blockedBy": None}
    # Same sim lands on the matching pr_view.mergeEtaSim (waiting queue PR).
    assert repo["prs"][0]["mergeEtaSim"] == waiting_sim


def test_dashboard_state_sim_absent_for_non_waiting_pr():
    # An UNMERGEABLE queue PR is not waiting => mergeEtaSim stays None even with ctx.
    prs = {"o/r": [PipelinePr(pr=_pr(number=12, in_merge_queue=True))]}
    queues = {"o/r": [_entry(pr_number=12, position=1, state="UNMERGEABLE")]}
    sim_ctx = {"o/r": {"duration_samples": [600], "eject_prob": 0.0}}
    st = dashboard_state(prs, queues, {}, {"o/r": False},
                         generated_at="x", sim_ctx=sim_ctx)
    assert st["repos"][0]["prs"][0]["mergeEtaSim"] is None


def test_dashboard_state_emits_deploy_backlog_from_deployed_envs():
    # Merged KinDash PRs: #1 live everywhere, #2 only in main-qa + admin-qa,
    # #3 nowhere yet. deployBacklog is derived purely from deployed_envs.
    prs = {"cairnea/KinDash": [
        PipelinePr(pr=_pr(number=1, repo="cairnea/KinDash", state="merged",
                          merged=True, stage="merged",
                          deployed_envs=("kindash / qa", "kindash / production",
                                         "kindash / admin-qa", "kindash / admin-production"))),
        PipelinePr(pr=_pr(number=2, repo="cairnea/KinDash", state="merged",
                          merged=True, stage="merged",
                          deployed_envs=("kindash / qa", "kindash / admin-qa"))),
        PipelinePr(pr=_pr(number=3, repo="cairnea/KinDash", state="merged",
                          merged=True, stage="merged", deployed_envs=())),
    ]}
    st = dashboard_state(prs, {}, {}, {"cairnea/KinDash": False}, generated_at="x")
    assert st["repos"][0]["deployBacklog"] == {
        "awaitingQa": 1, "awaitingProd": 2, "awaitingAdmin": 1}


def test_dashboard_state_omits_deploy_backlog_without_deploy_envs():
    # A repo with no classifiable deploy env carries no deployBacklog field.
    prs = {"o/r": [PipelinePr(pr=_pr(number=1, state="merged", merged=True,
                                     stage="merged"))]}
    st = dashboard_state(prs, {}, {}, {"o/r": False}, generated_at="x")
    assert "deployBacklog" not in st["repos"][0]


def test_dashboard_state_backward_compatible_without_sim_ctx():
    prs = {"o/r": [PipelinePr(pr=_pr(number=14, in_merge_queue=True))]}
    queues = {"o/r": [_entry(pr_number=14, position=1, state="QUEUED")]}
    st = dashboard_state(prs, queues, {}, {"o/r": False}, generated_at="x")
    assert st["repos"][0]["queue"]["waiting"][0]["sim"] is None
    assert st["repos"][0]["prs"][0]["mergeEtaSim"] is None


# --------------------------------------------------------------------------- #
# Task 6 wiring: deploy block, hasDeploy override, timeline emission            #
# --------------------------------------------------------------------------- #

def test_stage_result_merged_uses_timeline_facts_for_configured_repo():
    # Configured repo (timeline dict present): qa live + prod not → awaiting-prod.
    tl = {"qaLiveAt": "2026-07-12T01:00:00Z", "prodLiveAt": None}
    assert stage_result(_pr(state="merged", merged=True), tl)["stage"] == "awaiting-prod"
    # prod live → plain merged even though qa live too.
    tl2 = {"qaLiveAt": "2026-07-12T01:00:00Z", "prodLiveAt": "2026-07-12T02:00:00Z"}
    assert stage_result(_pr(state="merged", merged=True), tl2)["stage"] == "merged"
    # neither live → qa-deploy: the deploy block counts it awaitingQa, and the
    # Deploying tile must count it too (it used to read plain merged).
    tl3 = {"qaLiveAt": None, "prodLiveAt": None, "mergedAt": "2026-07-12T00:00:00Z"}
    assert stage_result(_pr(state="merged", merged=True), tl3)["stage"] == "qa-deploy"
    # ...unless superseded: merged before the newest prod-live merge, it rolled
    # out with it (compute_repo_deploy's #205 cut) → plain merged.
    assert stage_result(_pr(state="merged", merged=True), tl3,
                        newest_prod_merged_at="2026-07-12T05:00:00Z")["stage"] == "merged"
    tl4 = {"qaLiveAt": "2026-07-12T01:00:00Z", "prodLiveAt": None,
           "mergedAt": "2026-07-12T00:00:00Z"}
    assert stage_result(_pr(state="merged", merged=True), tl4,
                        newest_prod_merged_at="2026-07-12T05:00:00Z")["stage"] == "merged"
    # timeline facts win over the deployed_envs fallback: env-live but prod-facts
    # say merged → merged (not awaiting-prod).
    assert stage_result(
        _pr(state="merged", merged=True, deployed_envs=("qa",)), tl2
    )["stage"] == "merged"


def _deploy_block(**kw) -> dict:
    base = {"envs": [{"name": "qa", "liveSha": "abc", "reachable": True}],
            "awaitingQa": 1, "awaitingProd": 0,
            "chain": {"entries": [], "inFlight": None, "supersededCount": 0}}
    base.update(kw)
    return base


def test_dashboard_state_attaches_deploy_block_and_overrides_has_deploy():
    prs = {"o/r": [PipelinePr(pr=_pr(number=7, state="open"))]}
    block = _deploy_block()
    # has_deploy says False (stage-model derivation), but deploy_ctx presence wins.
    st = dashboard_state(prs, {}, {}, {"o/r": False}, generated_at="x",
                         deploy_ctx={"o/r": block})
    repo = st["repos"][0]
    assert repo["hasDeploy"] is True
    assert repo["deploy"] == block


def test_dashboard_state_no_deploy_block_keeps_derivation_and_omits_key():
    prs = {"o/r": [PipelinePr(pr=_pr(number=7, state="open"))]}
    # No deploy_ctx entry → keep the stage-model hasDeploy + no deploy key.
    st = dashboard_state(prs, {}, {}, {"o/r": True}, generated_at="x", deploy_ctx={})
    repo = st["repos"][0]
    assert repo["hasDeploy"] is True
    assert "deploy" not in repo


def test_pr_view_workflow_impact_gated_on_touches_workflows():
    touching = PipelinePr(pr=_pr(touches_workflows=True))
    impact = {"summary": ["+ lint joins the merge_group gate"]}
    v = pr_view(touching, workflow_impact=impact)
    assert v["touchesWorkflows"] is True
    assert v["workflowImpact"] == impact
    # Touching PR without a computed card → honest null.
    assert pr_view(touching)["workflowImpact"] is None
    # Non-touching PR never carries a card, even if one is passed.
    plain = PipelinePr(pr=_pr())
    v2 = pr_view(plain, workflow_impact=impact)
    assert v2["touchesWorkflows"] is False
    assert v2["workflowImpact"] is None


def test_dashboard_state_threads_workflow_impact_ctx():
    impact = {"summary": ["required-check set grows by 1: 3 → 4 checks"]}
    prs = {"o/r": [
        PipelinePr(pr=_pr(number=7, touches_workflows=True)),
        PipelinePr(pr=_pr(number=8)),
    ]}
    st = dashboard_state(
        prs, {}, {}, {"o/r": False}, generated_at="x",
        workflow_impact_ctx={"o/r": {7: impact, 8: impact}},
    )
    by_num = {p["number"]: p for p in st["repos"][0]["prs"]}
    assert by_num[7]["workflowImpact"] == impact
    assert by_num[8]["workflowImpact"] is None   # not touching → gated off


def test_dashboard_state_emits_timeline_for_merged_only():
    merged_tl = {"createdAt": None, "firstGreenAt": None, "enqueuedAt": None,
                 "mergedAt": "2026-07-12T00:00:00Z", "qaLiveAt": "2026-07-12T01:00:00Z",
                 "prodLiveAt": None}
    open_tl = {"mergedAt": None, "qaLiveAt": None, "prodLiveAt": None}
    prs = {"o/r": [
        PipelinePr(pr=_pr(number=7, state="merged", merged=True)),
        PipelinePr(pr=_pr(number=8, state="open")),
    ]}
    st = dashboard_state(
        prs, {}, {}, {"o/r": False}, generated_at="x",
        timeline_ctx={"o/r": {7: merged_tl, 8: open_tl}},
    )
    by_num = {p["number"]: p for p in st["repos"][0]["prs"]}
    # Merged PR carries the timeline verbatim + awaiting-prod from its qa fact.
    assert by_num[7]["timeline"] == merged_tl
    assert by_num[7]["stage"]["stage"] == "awaiting-prod"
    # Open PR stays timeline None even though a dict was passed for it.
    assert by_num[8]["timeline"] is None


def test_dashboard_state_emits_lane_health_only_for_repos_the_controller_vouches_for():
    prs = {"o/r": [PipelinePr(pr=_pr(number=1))],
           "o/other": [PipelinePr(pr=_pr(number=2, repo="o/other"))]}
    ctx = {"o/r": {"main": "amber", "tipSha": "5c8056c0", "tipCi": "pending"}}
    st = dashboard_state(prs, {}, {}, {}, generated_at="x", lane_health_ctx=ctx)
    by_repo = {r["repo"]: r for r in st["repos"]}
    assert by_repo["o/r"]["laneHealth"] == ctx["o/r"]
    # No verdict for a repo → no laneHealth key at all (the lane stays honestly blind).
    assert "laneHealth" not in by_repo["o/other"]
    # Backward compatible: callers that pass no ctx get frames without the key.
    st2 = dashboard_state(prs, {}, {}, {}, generated_at="x")
    assert all("laneHealth" not in r for r in st2["repos"])


# --- blocked-ahead ETAs (#3196) ---------------------------------------------


def test_queue_view_marks_eta_behind_unmergeable_head_as_blocked():
    # The KinDash shape: a poisoned UNMERGEABLE head; a building group and a
    # waiting entry behind it. Their per-slot ETAs assume the head passes.
    entries = [
        _entry(pr_number=20095, position=1, state="UNMERGEABLE"),
        _entry(pr_number=20100, position=2, batch_head_oid="g2",
               state="AWAITING_CHECKS", eta_seconds=2599),
        _entry(pr_number=20101, position=3, state="QUEUED"),
    ]
    q = queue_view(entries, None, sim_ctx=_sim_ctx())
    assert q["groups"][0]["blockedBy"] == 20095
    assert q["waiting"][0]["sim"]["blockedBy"] == 20095


def test_queue_view_marks_eta_behind_failing_group_as_blocked():
    entries = [
        _entry(pr_number=10, position=1, batch_head_oid="g1", group_checks="failing"),
        _entry(pr_number=11, position=2, batch_head_oid="g1", group_checks="failing"),
        _entry(pr_number=12, position=3, batch_head_oid="g2", group_checks="pending",
               eta_seconds=900),
        _entry(pr_number=13, position=4, state="QUEUED"),
    ]
    q = queue_view(entries, None, sim_ctx=_sim_ctx())
    groups = {g["oid"]: g for g in q["groups"]}
    # The failed group's own members are not "behind" it — their car reads failed.
    assert groups["g1"]["failed"] is True and groups["g1"]["blockedBy"] is None
    assert groups["g2"]["blockedBy"] == 10
    assert q["waiting"][0]["sim"]["blockedBy"] == 10


def test_queue_view_healthy_queue_has_no_blocker():
    entries = [
        _entry(pr_number=10, position=1, batch_head_oid="g1", group_checks="pending"),
        _entry(pr_number=11, position=2, state="QUEUED"),
    ]
    q = queue_view(entries, None, sim_ctx=_sim_ctx())
    assert q["groups"][0]["blockedBy"] is None
    assert q["waiting"][0]["sim"]["blockedBy"] is None


def test_dashboard_state_drops_group_eta_behind_blocker():
    # GitHub's estimatedTimeToMerge for a group behind a poisoned head is a
    # promise that cannot be kept: the stage ETA goes null and names the blocker.
    prs = {"o/r": [PipelinePr(pr=_pr(number=12, in_merge_queue=True))]}
    queues = {"o/r": [
        _entry(pr_number=11, position=1, state="UNMERGEABLE"),
        _entry(pr_number=12, position=2, batch_head_oid="g2",
               checks_total=4, checks_done=1, eta_seconds=2599),
    ]}
    st = dashboard_state(prs, queues, {}, {"o/r": False}, generated_at="x")
    stage = st["repos"][0]["prs"][0]["stage"]
    assert stage["percent"] == 25
    assert stage["etaSeconds"] is None
    assert stage["etaBlockedBy"] == 11


def test_queue_view_sim_p90_floored_by_history_less_time_waited():
    # Analytic p90 = 600; measured enqueue→merge p90 = 7200 and this entry has
    # waited 1200 s already => p90 floor 6000.
    entries = [_entry(pr_number=14, position=1, state="QUEUED", enqueued_at=10_000)]
    q = queue_view(entries, None,
                   sim_ctx=_sim_ctx(history_p90=7200, now_epoch=11_200))
    sim = q["waiting"][0]["sim"]
    assert sim["p50Secs"] == 600
    assert sim["p90Secs"] == 6000
    assert sim["historyP90Secs"] == 7200


def test_dashboard_state_pr_doctor_cleared_group_members_are_not_failed():
    # #3617: PR Doctor blamed #10 for the failed group; #11 shares the red car
    # (and its own merge checks are red) but is an innocent bystander.
    failing_merge = CheckGroup(kind="merge", checks=(_row(conclusion="failure"),),
                               total_seconds=0, cost_usd=None)
    prs = {"o/r": [PipelinePr(pr=_pr(number=n, in_merge_queue=True,
                                     check_groups=(failing_merge,)))
                   for n in (10, 11)]}
    queues = {"o/r": [
        _entry(pr_number=10, position=1, batch_head_oid="a", group_checks="failing"),
        _entry(pr_number=11, position=2, batch_head_oid="a", group_checks="failing",
               state="UNMERGEABLE"),
    ]}
    st = dashboard_state(prs, queues, {}, {"o/r": False}, generated_at="x",
                         queue_cleared_ctx={"o/r": {11}})
    assert _failed_buckets(st) == {10: "group-failed"}
    by_num = {p["number"]: p for p in st["repos"][0]["prs"]}
    assert by_num[11]["stage"]["substate"] == "queue-blocked"


# --- superseded red: a running re-run of the same workflow run (KinDash#22707) -----

def _kd22707(*, rerun: CheckDetail | None) -> PullRequestInfo:
    """KinDash#22707 at 17:30 UTC: attempt 1's ``ci`` gate FAILURE (17:11) is still
    in the rollup — its attempt-2 check run is not created until the re-run job it
    needs finishes — beside the attempt-2 re-run of ``pr-affected-tests``."""
    checks = [CheckDetail(name="ci", conclusion="failure", started_at="2026-12-10T17:11:35Z",
                          completed_at="2026-12-10T17:11:43Z", run_id=48593234460,
                          run_attempt=2 if rerun else 1),
              CheckDetail(name="lint", conclusion="success", started_at="2026-12-10T16:29:11Z",
                          completed_at="2026-12-10T16:32:33Z", run_id=48593234460,
                          run_attempt=2 if rerun else 1)]
    if rerun:
        checks.append(rerun)
    head = CheckGroup(kind="head", total_seconds=0, cost_usd=None, checks=(
        _row(name="ci", conclusion="failure"),
        _row(name="pr-affected-tests", status="IN_PROGRESS", conclusion="pending",
             required=False, overdue=True)))
    return _pr(checks="failing", stage="parked", checks_detail=tuple(checks),
               check_groups=(head,))


_RERUN = CheckDetail(name="pr-affected-tests", conclusion="pending",
                     started_at="2026-12-10T17:21:14Z", run_id=48593234460, run_attempt=2)


def test_red_superseded_by_a_running_rerun_reads_ci_retrying_and_surfaces_overdue():
    s = stage_result(_kd22707(rerun=_RERUN))
    assert (s["stage"], s["substate"]) == ("ci", "retrying")
    assert s["overdue"] is True  # the re-run is past its p50: on the row, not buried


def test_superseded_check_row_is_marked_rerun_in_progress():
    v = pr_view(PipelinePr(pr=_kd22707(rerun=_RERUN)))
    by_name = {c["name"]: c for c in v["checks"]}
    assert by_name["ci"]["rerunInProgress"] is True
    assert by_name["pr-affected-tests"]["rerunInProgress"] is False


def test_red_without_a_rerun_stays_ci_failed():
    s = stage_result(_kd22707(rerun=None))
    assert (s["stage"], s["substate"]) == ("parked", "ci-failed")


def test_one_unsuperseded_red_keeps_the_pr_failed():
    pr = _kd22707(rerun=_RERUN)
    other = CheckDetail(name="deploy-preview", conclusion="failure",
                        completed_at="2026-12-10T17:00:00Z", run_id=1, run_attempt=1)
    pr = replace(pr, checks_detail=(*pr.checks_detail, other))
    assert stage_result(pr)["substate"] == "ci-failed"


def test_pr_view_carries_the_fix_session():
    fix = FixSession(id="95df26cf", name="pr-doctor fix cairnea/KinDash#22707",
                     origin="pr-doctor", status="working", started_at="2026-12-10T17:18:00+00:00")
    v = pr_view(PipelinePr(pr=_pr(), fix_session=fix))
    assert v["fixSession"] == {"id": "95df26cf", "name": "pr-doctor fix cairnea/KinDash#22707",
                               "origin": "pr-doctor", "status": "working",
                               "startedAt": "2026-12-10T17:18:00+00:00"}
    assert pr_view(PipelinePr(pr=_pr()))["fixSession"] is None


def test_presumed_unmergeable_head_with_unknown_state_is_not_needs_rebase():
    from types import SimpleNamespace
    from server.pipeline.dashboard_state import _presumed_unmergeable_substate as f
    assert f(SimpleNamespace(merge_state_status="UNKNOWN", mergeable="UNKNOWN")) is None
    assert f(SimpleNamespace(merge_state_status="DIRTY", mergeable="UNKNOWN")) == "unmergeable"
