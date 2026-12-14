"""PR Doctor merge-queue group failures (#3617): pure attribution + planning, the
GraphQL parse, and the orchestrator's per-repo handler driven with fakes."""
from __future__ import annotations

import dataclasses

import pytest

from server.automations import pr_doctor_engine as engine
from server.automations import pr_doctor_queue as q
from server.github.pr_status import PullRequestInfo
from server.sessions.orchestrator import SessionOrchestrator

REPO = "o/r"


def _e(number, position, *, group="g1", head=None, failed=(), pending=False, paths=(),
       files=(), hold=False, transient=()):
    return q.GroupEntry(number=number, position=position, state="AWAITING_CHECKS",
                        group_sha=group, head_sha=head or f"h{number}",
                        head_ref=f"feat/{number}", node_id=f"PR_{number}",
                        failed_jobs=tuple(failed), transient_jobs=tuple(transient),
                        pending=pending,
                        failure_paths=tuple(paths), files=tuple(files), human_hold=hold)


def _snap(*entries, main_failed=()):
    return q.QueueSnapshot(REPO, tuple(entries), main_sha="m",
                           main_failed_jobs=frozenset(main_failed))


# --- attribute ----------------------------------------------------------------

def test_no_failed_group_is_no_attribution():
    assert q.attribute(_snap(_e(1, 1), _e(2, 2, pending=True))) is None


def test_first_failing_entry_behind_passed_groups_is_the_culprit():
    # #1's group passed, so main+#1 is green: #2 (its own group) broke it, and #3
    # (behind, failing only because it stacks on #2) is innocent.
    snap = _snap(_e(1, 1, group="g1"), _e(2, 2, group="g2", failed=["test: server (1/2)"]),
                 _e(3, 3, group="g3", failed=["test: server (1/2)"]))
    att = q.attribute(snap)
    assert (att.verdict, att.culprit, att.evidence) == (q.CULPRIT, 2, q.ISOLATED)
    assert att.candidates == (2,) and att.innocent == (3,)
    assert att.jobs == ("test: server (1/2)",)


def test_main_red_on_the_same_jobs_blames_no_pr():
    snap = _snap(_e(1, 1, failed=["server"]), _e(2, 2, failed=["server"]),
                 main_failed=["server"])
    att = q.attribute(snap)
    assert att.verdict == q.MAIN and att.culprit is None
    assert set(att.innocent) == {1, 2}


def test_rollup_only_red_is_not_a_failure():
    assert q.failed_group_jobs([("CI / ci-gate", "failure"), ("server", "success")]) == ()


def test_batch_member_whose_diff_touches_the_failing_test_is_blamed():
    red = {"failed": ["server"], "paths": ["server/tests/test_users.py"]}
    snap = _snap(
        _e(1, 1, group="g", files=["docs/a.md"], **red),
        _e(2, 2, group="g", files=["server/routes/users.py"], **red),
        _e(3, 3, group="g", files=["web/x.ts"], **red))
    att = q.attribute(snap)
    assert (att.verdict, att.culprit, att.evidence) == (q.CULPRIT, 2, q.FILES)
    assert att.innocent == (1, 3)


def test_two_diffs_touching_the_failure_is_a_pair_fixed_on_the_later():
    red = {"failed": ["server"], "paths": ["server/tests/test_users.py"]}
    snap = _snap(
        _e(1, 1, group="g", files=["server/routes/users.py"], **red),
        _e(2, 2, group="g", files=["server/tests/test_users.py"], **red))
    att = q.attribute(snap)
    assert (att.verdict, att.culprit, att.earlier) == (q.PAIR, 2, 1)


def test_batch_without_evidence_is_unknown():
    snap = _snap(*(_e(n, n, group="g", failed=["x"]) for n in (1, 2, 3)))
    att = q.attribute(snap)
    assert att.verdict == q.UNKNOWN and att.candidates == (1, 2, 3)


def test_entry_ahead_still_running_stays_a_suspect():
    snap = _snap(_e(1, 1, group="g1"), _e(2, 2, group="g2", pending=True),
                 _e(3, 3, group="g3", failed=["x"]))
    assert q.attribute(snap).candidates == (2, 3)


def test_overlap_score_matches_stems():
    assert q.overlap_score(("a/foo.ts",), ("b/foo.test.ts",)) == 1
    assert q.overlap_score(("a/foo.ts",), ("a/foo.ts",)) == 2
    assert q.overlap_score(("a/index.ts",), ("b/index.test.ts",)) == 0


# --- plan_group ---------------------------------------------------------------

def _culprit_snap(group="g2", *, transient=("server",)):
    """#2 broke its group; by default only by timing out, so a retry could pass."""
    return _snap(_e(1, 1, group="g1"),
                 _e(2, 2, group=group, failed=["server"], transient=transient),
                 _e(3, 3, group="g3", failed=["server"], transient=transient))


def test_isolated_culprit_without_mutation_is_fixed_straight_away():
    snap = _culprit_snap()
    plan = q.plan_group(q.attribute(snap), snap, {}, mutate=False)
    assert plan.fix == 2 and plan.dequeue == () and plan.requeue == () and plan.report


def test_isolated_culprit_is_requeued_once_then_fixed_and_dequeued():
    snap = _culprit_snap()
    att = q.attribute(snap)
    first = q.plan_group(att, snap, {}, mutate=True)
    assert first.requeue == (2,) and first.probe == 2 and first.fix is None
    mem = q.Memory({})
    mem.add_probe(snap.entries[1], att.group_sha, att.jobs, "t")
    mem.mark_reported(att.group_sha)
    # Same group still showing: waiting on the retry, nothing reported again.
    waiting = q.plan_group(att, snap, mem.row, mutate=True)
    assert waiting.fix is None and waiting.requeue == () and not waiting.report
    # The retry failed again at the same head (new group): a real break.
    again = _culprit_snap(group="g2b")
    second = q.plan_group(q.attribute(again), again, mem.row, mutate=True)
    assert second.fix == 2 and second.dequeue == (2,) and second.report


def test_hard_job_failure_skips_the_flake_probe_and_is_ejected():
    # #3780: a job that ran and failed fails again deterministically — re-queueing
    # it only locks its author out of pushing the fix.
    snap = _culprit_snap(transient=())
    plan = q.plan_group(q.attribute(snap), snap, {}, mutate=True)
    assert plan.requeue == () and plan.probe is None
    assert plan.fix == 2 and plan.dequeue == (2,)


def test_a_job_with_a_recorded_flake_still_earns_the_retry():
    snap = _culprit_snap(transient=())
    memory = {"flakes": [{"pr": 9, "head": "h9", "jobs": ["server"], "at": "t"}]}
    plan = q.plan_group(q.attribute(snap), snap, memory, mutate=True)
    assert plan.requeue == (2,) and plan.probe == 2 and plan.fix is None


def test_one_hard_failure_among_transient_ones_is_hard():
    snap = _snap(_e(1, 1, group="g1"),
                 _e(2, 2, group="g2", failed=["server", "web"], transient=["web"]))
    assert not q.retry_may_pass(snap.entries[1], {})
    plan = q.plan_group(q.attribute(snap), snap, {}, mutate=True)
    assert plan.probe is None and plan.dequeue == (2,)


def test_transient_group_jobs_only_counts_timeouts_and_startup_failures():
    # A job reported twice (re-run) is hard if either attempt really failed.
    checks = [("CI / server", "timed_out"), ("server", "failure"),
              ("web", "startup_failure"), ("lint", "timed_out"), ("ci-gate", "failure"),
              ("docs", "success")]
    assert q.failed_group_jobs(checks) == ("server", "web", "lint")
    assert q.transient_group_jobs(checks) == ("web", "lint")


def test_file_evidence_skips_the_flake_probe():
    snap = _snap(_e(1, 1, group="g1"),
                 _e(2, 2, group="g2", failed=["server"], paths=["a/foo.test.ts"],
                    files=["a/foo.ts"]))
    plan = q.plan_group(q.attribute(snap), snap, {}, mutate=True)
    assert plan.fix == 2 and plan.dequeue == (2,) and plan.probe is None


def test_held_culprit_is_fixed_but_never_moved_in_the_queue():
    snap = _snap(_e(1, 1, group="g1"), _e(2, 2, group="g2", failed=["server"], hold=True))
    plan = q.plan_group(q.attribute(snap), snap, {}, mutate=True)
    assert plan.fix == 2 and plan.requeue == () and plan.dequeue == () and plan.probe is None


def test_main_verdict_plans_nothing_but_a_report():
    snap = _snap(_e(1, 1, failed=["server"]), main_failed=["server"])
    plan = q.plan_group(q.attribute(snap), snap, {}, mutate=True)
    assert plan.report and plan.fix is None and plan.requeue == () and plan.dequeue == ()


def test_unknown_batch_requeues_the_later_half_once_and_never_a_held_pr():
    snap = _snap(_e(1, 1, group="g", failed=["x"]), _e(2, 2, group="g", failed=["x"]),
                 _e(3, 3, group="g", failed=["x"], hold=True),
                 _e(4, 4, group="g", failed=["x"]))
    att = q.attribute(snap)
    assert q.plan_group(att, snap, {}, mutate=True).requeue == (4,)
    assert q.plan_group(att, snap, {"reported": ["g"]}, mutate=True).requeue == ()
    assert q.plan_group(att, snap, {}, mutate=False).requeue == ()


def test_flake_is_a_probe_whose_retry_passed_at_the_same_head():
    mem = {"probes": {"2": {"head": "h2", "group": "g2", "jobs": ["server"]}}}
    passed = _snap(_e(1, 1, group="g1"), _e(2, 2, group="g2b"))
    assert q.flakes_from(passed, mem, {}) == [{"pr": 2, "head": "h2", "jobs": ["server"]}]
    still = _snap(_e(2, 2, group="g2", failed=["server"]))
    assert q.flakes_from(still, mem, {}) == []
    assert q.flakes_from(_snap(), mem, {2: "h2"})[0]["pr"] == 2  # merged unchanged
    assert q.stale_probes(_snap(), mem, {2: "other"}) == ["2"]


def test_memory_is_bounded():
    mem = q.Memory({})
    for i in range(q.MAX_REPORTED + 5):
        mem.mark_reported(f"g{i}")
    assert len(mem.row["reported"]) == q.MAX_REPORTED
    for i in range(q.MAX_FLAKES + 5):
        mem.add_flake({"pr": i}, "t")
    assert len(mem.row["flakes"]) == q.MAX_FLAKES


def test_attributed_pr_only_names_a_blamed_pr():
    snap = _culprit_snap()
    mem = q.Memory({})
    mem.attribute_jobs(q.attribute(snap), "t")
    assert q.attributed_pr(mem.row, "CI / server") == 2
    main = _snap(_e(1, 1, failed=["server"]), main_failed=["server"])
    mem.attribute_jobs(q.attribute(main), "t")
    assert q.attributed_pr(mem.row, "server") is None
    assert q.attributed_pr(None, "server") is None


def test_describe_names_culprit_and_action():
    snap = _culprit_snap()
    att = q.attribute(snap)
    text = q.describe(REPO, att, q.plan_group(att, snap, {}, mutate=False), mutate=False)
    assert "caused by #2" in text and "fixing #2" in text and "1 other PR(s) cleared" in text


# --- GraphQL --------------------------------------------------------------------

def test_query_is_balanced_and_names_the_repo():
    text = q.build_queue_query("cairnea/KinDash")
    assert text.count("{") == text.count("}")
    assert 'owner: "cairnea"' in text and "mergeQueue" in text and "annotations" in text


def test_parse_queue_response():
    def run(name, conclusion, status="COMPLETED", paths=()):
        return {"__typename": "CheckRun", "name": name, "status": status,
                "conclusion": conclusion,
                "annotations": {"nodes": [{"path": p} for p in paths]}}

    resp = {"data": {"repository": {
        "defaultBranchRef": {"target": {"oid": "m1", "statusCheckRollup": {"contexts": {
            "nodes": [run("lint", "FAILURE"), run("server", "SUCCESS")]}}}},
        "mergeQueue": {"entries": {"nodes": [
            {"position": 1, "state": "MERGEABLE",
             "headCommit": {"oid": "g1", "statusCheckRollup": {"contexts": {"nodes": [
                 run("server", "SUCCESS")]}}},
             "pullRequest": {"id": "PR_a", "number": 10, "headRefOid": "h10",
                             "headRefName": "feat/a", "labels": {"nodes": []},
                             "files": {"nodes": [{"path": "a.py"}]}}},
            {"position": 2, "state": "UNMERGEABLE",
             "headCommit": {"oid": "g2", "statusCheckRollup": {"contexts": {"nodes": [
                 run("CI / test: server (1/2)", "FAILURE",
                     paths=["server/tests/test_x.py", ".github/workflows/ci.yml"]),
                 run("CI / ci-gate", "FAILURE"),
                 run("web", None, status="IN_PROGRESS"),
                 {"__typename": "StatusContext", "context": "legacy", "state": "PENDING"}]}}},
             "pullRequest": {"id": "PR_b", "number": 11, "headRefOid": "h11",
                             "headRefName": "feat/b",
                             "labels": {"nodes": [{"name": "hold:human"}]},
                             "files": {"nodes": [{"path": "server/x.py"}]}}},
            {"position": 3, "state": "QUEUED", "headCommit": None, "pullRequest": None},
        ]}}}}}
    snap = q.parse_queue_response(resp, REPO)
    assert snap.main_sha == "m1" and snap.main_failed_jobs == frozenset({"lint"})
    first, second = snap.entries
    assert first.passed and first.files == ("a.py",) and first.node_id == "PR_a"
    assert second.failed_jobs == ("test: server (1/2)",) and second.transient_jobs == ()
    assert second.failure_paths == ("server/tests/test_x.py",)
    assert second.pending and second.human_hold and not second.passed


def test_parse_tolerates_an_empty_answer():
    snap = q.parse_queue_response({}, REPO)
    assert snap.entries == () and snap.main_failed_jobs == frozenset()


def test_session_fix_kind_is_gated_by_its_own_flag_and_attempt_cap():
    cfg = {"auto_fix_queue_group_failures": True, "max_attempts": 2}
    assert isinstance(engine.plan_recovery(q.KIND, "auto", cfg, {}), engine.SessionFix)
    assert isinstance(engine.plan_recovery(q.KIND, "auto", {}, {}), engine.Propose)
    assert isinstance(engine.plan_recovery(q.KIND, "auto", cfg, {"total_attempts": 2}),
                      engine.GiveUp)


def test_prompt_names_the_jobs_and_the_pair_partner():
    from server.sessions.pr_fix import build_queue_group_fix_prompt
    pr = PullRequestInfo(number=2, url="u", state="open", checks="passing", title="t",
                         head_ref="feat/2", in_merge_queue=True, auto_merge_enabled=True)
    text = build_queue_group_fix_prompt(REPO, pr, jobs=("server",), paths=("a/b.py",),
                                        earlier=1, group_sha="abcdef0123456789")
    assert "`server`" in text and "o/r#1" in text and "`a/b.py`" in text
    assert "abcdef012345" in text and "HEAD:feat/2" in text


# --- orchestrator wiring ----------------------------------------------------------

class _Ctx:
    def __init__(self):
        self.states: dict[str, dict] = {}
        self.events: list[dict] = []

    async def get_target_state(self, target):
        return dict(self.states.get(target) or {})

    async def set_target_state(self, target, state):
        self.states[target] = dict(state)

    async def compare_target_state(self, target, expected, state, **_kw):
        self.states[target] = dict(state)
        return True

    async def emit(self, level, summary, *, kind=None, target=None, session_id=None,
                   detail=None):
        self.events.append({"level": level, "summary": summary, "kind": kind,
                            "target": target, "detail": detail})


class _Orch:
    _pr_doctor_queue_repo = SessionOrchestrator._pr_doctor_queue_repo
    _pr_doctor_queue_fix = SessionOrchestrator._pr_doctor_queue_fix
    _pr_doctor_give_up = SessionOrchestrator._pr_doctor_give_up
    _pr_doctor_report_skip = SessionOrchestrator._pr_doctor_report_skip

    def __init__(self, snaps, prs):
        self._snaps = list(snaps)
        self._prs = {p.head_ref: p for p in prs}
        self._pr_doctor_ctx = _Ctx()
        self._cicd_ctx = _Ctx()
        self.mutations: list[tuple[str, int]] = []
        self.fixes: list[dict] = []

    async def _pr_doctor_queue_snapshot(self, repo):
        return self._snaps.pop(0) if len(self._snaps) > 1 else self._snaps[0]

    async def _backlog_pr_doctor_active(self, repo):
        return True

    async def _pr_autofix_paused_session(self, repo, branch):
        return None

    def _pr_doctor_owning_rec(self, repo, branch):
        return None

    def _pr_doctor_info_for(self, repo, branch):
        return self._prs.get(branch)

    async def _pr_doctor_queue_mutation(self, repo, entry, op):
        self.mutations.append((op, entry.number))
        return True

    async def _pr_doctor_session_fix(self, repo, branch, info, kind, rec, *,
                                     expected_state=None, recheck_live=False, queue=None):
        target = f"{repo}#{info.number}"
        state = engine.record_attempt(engine.apply_rearm(expected_state or {}, info),
                                      engine.SessionFix(kind), info.head_sha)
        self._pr_doctor_ctx.states[target] = state
        self.fixes.append({"target": target, "kind": kind, "queue": queue})
        return "spawned", "s1", None

    async def tick(self, config, mode="auto"):
        prs = list(self._prs.values())
        row = await self._cicd_ctx.get_target_state(q.row_key(REPO))
        await self._pr_doctor_queue_repo(REPO, prs, mode, config, row)


def _info(number, head=None, state="open"):
    return PullRequestInfo(number=number, url=f"https://github.com/o/r/pull/{number}",
                           state=state, checks="passing", title=f"pr {number}",
                           head_sha=head or f"h{number}", head_ref=f"feat/{number}",
                           in_merge_queue=True, auto_merge_enabled=True)


CFG = {"auto_fix_queue_group_failures": True, "max_attempts": 3}


@pytest.mark.asyncio
async def test_culprit_gets_a_fix_session_and_is_dequeued_innocents_untouched():
    snap = _culprit_snap()
    orch = _Orch([snap], [_info(1), _info(2), _info(3)])
    await orch.tick({**CFG, "queue_group_mutate_queue": False})
    assert [f["target"] for f in orch.fixes] == ["o/r#2"]
    assert orch.fixes[0]["kind"] == q.KIND and orch.fixes[0]["queue"]["jobs"] == ("server",)
    assert orch.mutations == []  # mutation toggle off: the fix's own push dequeues it
    reports = [e for e in orch._pr_doctor_ctx.events if e["kind"] == q.KIND]
    assert len(reports) == 1 and reports[0]["target"] == "o/r#2"
    assert reports[0]["detail"]["innocent"] == [3]
    assert not any(e["target"] in ("o/r#1", "o/r#3") for e in orch._pr_doctor_ctx.events)
    row = orch._cicd_ctx.states[q.row_key(REPO)]
    assert row["innocent"] == [3] and q.attributed_pr(row, "server") == 2

    # Same group next sweep: no second report, no second session (per-head dedupe).
    await orch.tick({**CFG, "queue_group_mutate_queue": False})
    assert len(orch.fixes) == 1
    assert len([e for e in orch._pr_doctor_ctx.events if e["kind"] == q.KIND]) == 1


@pytest.mark.asyncio
async def test_culprit_with_evidence_is_dequeued_when_mutation_is_allowed():
    snap = _snap(_e(1, 1, group="g1"),
                 _e(2, 2, group="g2", failed=["server"], paths=["a/foo.test.ts"],
                    files=["a/foo.ts"]))
    orch = _Orch([snap], [_info(1), _info(2)])
    await orch.tick({**CFG, "queue_group_mutate_queue": True})
    assert [f["target"] for f in orch.fixes] == ["o/r#2"]
    assert orch.mutations == [("dequeue", 2)]


@pytest.mark.asyncio
async def test_hard_failure_is_ejected_not_requeued_even_without_a_fix_session():
    # #3780: cairnea/KinDash#22952 failed its group deterministically and its own
    # author's session already held the fix — PR Doctor re-queued it, so the push
    # was rejected. No re-queue; dequeued once even though no fix session went out.
    snap = _culprit_snap(transient=())
    orch = _Orch([snap], [_info(1), _info(2), _info(3)])
    orch._pr_doctor_ctx.states["o/r#2"] = {"total_attempts": 3}  # no fix will go out
    cfg = {**CFG, "queue_group_mutate_queue": True}
    await orch.tick(cfg)
    assert orch.fixes == [] and orch.mutations == [("dequeue", 2)]
    await orch.tick(cfg)  # the same failed group re-read: not dequeued again
    assert orch.mutations == [("dequeue", 2)]


@pytest.mark.asyncio
async def test_main_regression_blames_no_pr():
    snap = _snap(_e(1, 1, failed=["server"]), _e(2, 2, failed=["server"]),
                 main_failed=["server"])
    orch = _Orch([snap], [_info(1), _info(2)])
    await orch.tick({**CFG, "queue_group_mutate_queue": True})
    assert orch.fixes == [] and orch.mutations == []
    (report,) = [e for e in orch._pr_doctor_ctx.events if e["kind"] == q.KIND]
    assert report["target"] == REPO and report["detail"]["verdict"] == q.MAIN
    assert q.attributed_pr(orch._cicd_ctx.states[q.row_key(REPO)], "server") is None


@pytest.mark.asyncio
async def test_flaky_group_failure_is_requeued_once_and_recorded():
    failing = _culprit_snap()
    passed = _snap(_e(1, 1, group="g1"), _e(2, 2, group="g2b"), _e(3, 3, group="g3b"))
    orch = _Orch([failing, failing, passed], [_info(1), _info(2), _info(3)])
    cfg = {**CFG, "queue_group_mutate_queue": True}
    await orch.tick(cfg)
    assert orch.mutations == [("dequeue", 2), ("enqueue", 2)] and orch.fixes == []
    await orch.tick(cfg)  # retry still running: no second re-queue
    assert orch.mutations == [("dequeue", 2), ("enqueue", 2)]
    await orch.tick(cfg)  # retry passed with no change: a flake
    assert orch.fixes == []
    flakes = [e for e in orch._pr_doctor_ctx.events if e["kind"] == "queue_flake"]
    assert len(flakes) == 1 and flakes[0]["target"] == "o/r#2"
    assert [e["kind"] for e in orch._cicd_ctx.events] == ["queue_flake"]
    row = orch._cicd_ctx.states[q.row_key(REPO)]
    assert row["flakes"][0]["pr"] == 2 and not row.get("probes")


@pytest.mark.asyncio
async def test_max_attempts_is_respected_with_a_single_gave_up():
    orch = _Orch([_culprit_snap()], [_info(1), _info(2), _info(3)])
    orch._pr_doctor_ctx.states["o/r#2"] = {"total_attempts": 3}
    for _ in range(3):
        await orch.tick({**CFG, "queue_group_mutate_queue": False})
    assert orch.fixes == []
    gave_up = [e for e in orch._pr_doctor_ctx.events if e["kind"] == "gave_up"]
    assert len(gave_up) == 1 and gave_up[0]["target"] == "o/r#2"


@pytest.mark.asyncio
async def test_propose_mode_never_spawns():
    orch = _Orch([_culprit_snap()], [_info(1), _info(2), _info(3)])
    await orch.tick({**CFG, "queue_group_mutate_queue": True}, mode="propose")
    assert orch.fixes == [] and orch.mutations == []
    assert any(e["kind"] == "skipped" and "proposed" in e["summary"]
               for e in orch._pr_doctor_ctx.events)


@pytest.mark.asyncio
async def test_stale_cache_head_defers_the_fix():
    orch = _Orch([_culprit_snap()], [_info(1), _info(2, head="older"), _info(3)])
    await orch.tick({**CFG, "queue_group_mutate_queue": False})
    assert orch.fixes == []


def test_entry_is_frozen():
    with pytest.raises(dataclasses.FrozenInstanceError):
        _e(1, 1).number = 2  # type: ignore[misc]


def test_config_defaults_turn_the_kind_and_queue_moves_on():
    from server.automations.pr_doctor import PrDoctor
    defaults = {f.key: f.default for f in PrDoctor.config_schema}
    assert defaults["auto_fix_queue_group_failures"] is True
    assert defaults["queue_group_mutate_queue"] is True


# --- cross-group correlation (#3683) ------------------------------------------------

from datetime import datetime, timedelta, timezone  # noqa: E402

NOW = datetime(2026, 12, 6, 0, 0, tzinfo=timezone.utc)
UNIT = "test: unit (4/4)"
INVARIANT = "mobile/src/__tests__/mobile-client-routes-exist-on-server.test.ts"


def _batch(group, numbers, *, job=UNIT, paths=(INVARIANT,), heads=None):
    heads = heads or {}
    return _snap(*(_e(n, i + 1, group=group, failed=[job], paths=paths, head=heads.get(n))
                   for i, n in enumerate(numbers)))


def _history(*snaps, at=NOW - timedelta(minutes=30)):
    mem = q.Memory({})
    for snap in snaps:
        mem.record_group(q.history_record(q.attribute(snap), snap, at.isoformat()))
    return mem.row["history"]


def test_same_test_failing_in_groups_sharing_one_pr_names_it_recurrent():
    hist = _history(_batch("gA", (21, 22, 75)))
    snap = _batch("gB", (58, 70, 66, 75))
    att = q.correlate(q.attribute(snap), snap, hist, NOW)
    assert (att.verdict, att.culprit, att.evidence) == (q.CULPRIT, 75, q.RECURRENT)
    assert att.evidence_groups == ("gA", "gB") and att.innocent == (58, 70, 66)
    assert att.paths == (INVARIANT,)
    plan = q.plan_group(att, snap, {}, mutate=True)
    # A recurrence already is the retry: no flake probe, straight to fix + dequeue.
    assert plan.fix == 75 and plan.dequeue == (75,) and plan.requeue == () and plan.probe is None


def test_failures_with_no_common_pr_stay_unknown():
    hist = _history(_batch("gA", (1, 2)))
    snap = _batch("gB", (3, 4))
    att = q.correlate(q.attribute(snap), snap, hist, NOW)
    assert att.verdict == q.UNKNOWN and att.culprit is None and att.evidence_groups == ()


def test_groups_sharing_several_prs_stay_unknown():
    hist = _history(_batch("gA", (1, 2, 3)))
    snap = _batch("gB", (1, 2, 4))
    assert q.correlate(q.attribute(snap), snap, hist, NOW).verdict == q.UNKNOWN


def test_different_failing_tests_on_the_same_job_are_not_a_recurrence():
    hist = _history(_batch("gA", (1, 2), paths=("a.test.ts",)))
    snap = _batch("gB", (2, 3), paths=("b.test.ts",))
    assert q.correlate(q.attribute(snap), snap, hist, NOW).verdict == q.UNKNOWN
    # With no test ids on either side, the job alone matches.
    hist = _history(_batch("gA", (1, 2), paths=()))
    snap = _batch("gB", (2, 3), paths=())
    assert q.correlate(q.attribute(snap), snap, hist, NOW).culprit == 2
    # A different job never matches.
    snap = _batch("gB", (2, 3), job="lint", paths=())
    assert q.correlate(q.attribute(snap), snap, hist, NOW).verdict == q.UNKNOWN


def test_a_pushed_head_or_old_evidence_does_not_count():
    hist = _history(_batch("gA", (1, 2)))
    moved = _batch("gB", (2, 3), heads={2: "fixed"})
    assert q.correlate(q.attribute(moved), moved, hist, NOW).verdict == q.UNKNOWN
    old = _history(_batch("gA", (1, 2)), at=NOW - timedelta(hours=7))
    snap = _batch("gB", (2, 3))
    assert q.correlate(q.attribute(snap), snap, old, NOW).verdict == q.UNKNOWN


def test_the_same_group_seen_again_is_not_its_own_evidence():
    snap = _batch("gA", (1, 2))
    hist = _history(snap, snap)
    assert len(hist) == 1
    assert q.correlate(q.attribute(snap), snap, hist, NOW).verdict == q.UNKNOWN


def test_recurrence_confirms_an_isolated_culprit_without_a_probe():
    hist = _history(_batch("gA", (1, 2)))
    snap = _snap(_e(9, 1, group="g9"), _e(2, 2, group="gB", failed=[UNIT], paths=[INVARIANT]))
    att = q.correlate(q.attribute(snap), snap, hist, NOW)
    assert (att.culprit, att.evidence) == (2, q.RECURRENT)
    assert q.plan_group(att, snap, {}, mutate=True).probe is None
    # Files evidence is left alone.
    files = _snap(_e(2, 1, group="gB", failed=[UNIT], paths=["a/foo.test.ts"],
                     files=["a/foo.ts"]))
    assert q.correlate(q.attribute(files), files, hist, NOW).evidence == q.FILES


def test_main_regression_is_never_recorded():
    snap = _snap(_e(1, 1, failed=["server"]), main_failed=["server"])
    assert q.history_record(q.attribute(snap), snap, "t") is None


def test_history_is_bounded():
    mem = q.Memory({})
    for i in range(q.MAX_HISTORY + 5):
        mem.record_group({"group": f"g{i}", "jobs": [], "tests": [], "members": {}, "at": "t"})
    assert len(mem.row["history"]) == q.MAX_HISTORY


def test_recurrent_prompt_says_its_own_ci_skipped_the_test():
    from server.sessions.pr_fix import build_queue_group_fix_prompt
    pr = PullRequestInfo(number=75, url="u", state="open", checks="passing", title="t",
                         head_ref="feat/75", in_merge_queue=True, auto_merge_enabled=True)
    text = build_queue_group_fix_prompt(REPO, pr, jobs=(UNIT,), paths=(INVARIANT,),
                                        recurrent_groups=3)
    assert "recurred in 3 merge groups" in text and "did not run the failing test" in text
    assert INVARIANT in text
    plain = build_queue_group_fix_prompt(REPO, pr, jobs=(UNIT,))
    assert "recurred" not in plain


@pytest.mark.asyncio
async def test_recurrent_culprit_is_dequeued_and_innocents_requeued_at_most_once():
    first = _batch("gA", (1, 2, 75))
    second = _batch("gB", (75, 3))
    orch = _Orch([first, second], [_info(1), _info(2), _info(3), _info(75)])
    cfg = {**CFG, "queue_group_mutate_queue": True}
    await orch.tick(cfg)  # no evidence yet: split the batch once
    assert orch.mutations == [("dequeue", 2), ("enqueue", 2), ("dequeue", 75), ("enqueue", 75)]
    assert orch.fixes == []
    await orch.tick(cfg)  # the same failure again, only #75 in common
    assert [f["target"] for f in orch.fixes] == ["o/r#75"]
    assert orch.fixes[0]["queue"]["recurrent_groups"] == 2
    assert orch.mutations[4:] == [("dequeue", 75)]
    reports = [e for e in orch._pr_doctor_ctx.events if e["kind"] == q.KIND]
    detail = reports[-1]["detail"]
    assert detail["evidence"] == q.RECURRENT and detail["culprit"] == 75
    assert detail["evidence_groups"] == ["gA", "gB"] and detail["tests"] == [INVARIANT]
    assert detail["innocent"] == [3]
    assert "failed in 2 groups that share only it" in reports[-1]["summary"]
    await orch.tick(cfg)  # same group next sweep: nothing more moves
    assert len(orch.fixes) == 1 and orch.mutations[5:] == []
    innocent_moves = [n for op, n in orch.mutations if op == "enqueue" and n != 75]
    assert innocent_moves == [2]
