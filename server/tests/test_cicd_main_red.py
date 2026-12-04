"""Red default branch (#3667): CI/CD Doctor watches a repo's default-branch tip.

A repo with no merge queue never trips the systemic rule. These drive the episode
state machine in ``SystemicRedLoop`` (detect, flake re-run, one finding and one fix
session per first red SHA, auto-resolve, propose vs correct, systemic skip) over the
in-memory seams of test_cicd_systemic_loop, plus the CiFinding store round trip.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json

from sqlalchemy import select

from server.automations.cicd import main_red as mr
from server.automations.cicd.systemic import JobObs, RunObs
from server.automations.cicd.systemic_loop import SystemicRedLoop
from server.tests.test_cicd_systemic_loop import FakeCtx, Seams

REPO = "steiner385/viberpit"
MIN = 60.0
T0 = 1_796_400_000.0
REQUIRED = "lint-and-test"
WF_CI, WF_WEB = 11, 12
SHA_A, SHA_B, SHA_C = "a" * 40, "b" * 40, "c" * 40
KEY = f"main-red:{REPO}"

_ids = iter(range(10_000, 10_000_000))


def _job(name: str, conclusion: str, done: float, *, status: str = "completed") -> JobObs:
    return JobObs(name=name, conclusion=conclusion if status == "completed" else "",
                  status=status, completed_ts=done if status == "completed" else None,
                  job_id=next(_ids))


def _push(sha: str, created: float, *, wf: int = WF_CI, job: str = REQUIRED,
          conclusion: str = "success", status: str = "completed",
          extra: tuple[JobObs, ...] = ()) -> RunObs:
    return RunObs(run_id=next(_ids), workflow_id=wf, event="push", head_branch="master",
                  head_sha=sha, created_ts=created, status=status,
                  conclusion=conclusion if status == "completed" else "",
                  jobs=(_job(job, conclusion, created + MIN, status=status), *extra))


def _rerun(run: RunObs, conclusion: str, *, status: str = "completed",
           at: float | None = None) -> RunObs:
    """GitHub's re-run: same run id, attempt + 1, the failed job re-executed."""
    done = (at if at is not None else run.created_ts) + 30 * MIN
    jobs = tuple(_job(j.name, conclusion, done, status=status)
                 if j.conclusion == "failure" else j for j in run.jobs)
    return dataclasses.replace(run, attempt=run.attempt + 1, status=status,
                               conclusion=conclusion if status == "completed" else "",
                               jobs=jobs)


class MainRedSeams(Seams):
    """Adds the main-red seams: branch meta, the re-run, and the finding store."""

    def __init__(self, mode: str = "correct", **config):
        super().__init__(mode, **config)
        self.now = T0
        self.branch, self.required = "master", {REQUIRED}
        self.reruns: list[int] = []
        self.rerun_ok = True
        self.findings: dict[str, dict] = {}
        self.flaky = ["server/tests/test_x.py::test_flaky"]
        self.log_text = "2026-12-04T10:00:00Z ##[error]AssertionError: expected 3, got 4\n"
        self.branches: list[str | None] = []

    def loop(self, ctx: FakeCtx) -> SystemicRedLoop:
        return SystemicRedLoop(
            ctx, read_config=self.read_config, list_repos=self.list_repos,
            fetch_runs=self.fetch_runs, fetch_log=self.fetch_log, file_issue=self.file_issue,
            comment_issue=self.comment_issue, edit_issue_body=self.edit_issue_body,
            add_label=self.add_label, remove_label=self.remove_label,
            close_issue=self.close_issue, issue_snapshot=self.issue_snapshot,
            notify=self.notify, spawn_fix=self.spawn_fix,
            failed_hourly_counts=self.failed_hourly_counts,
            alarms_in_alarm=self.alarms_in_alarm, clock=lambda: self.now,
            fetch_repo_meta=self.fetch_repo_meta, rerun_failed=self.rerun_failed,
            upsert_finding=self.upsert_finding, resolve_finding=self.resolve_finding,
            open_flaky_tests=self.open_flaky_tests)

    async def list_repos(self, config):
        return [REPO]

    async def fetch_runs(self, repo, event, since, branch):
        if event == "push":
            self.branches.append(branch)
        return await super().fetch_runs(repo, event, since, branch)

    async def fetch_repo_meta(self, repo):
        return self.branch, set(self.required)

    async def rerun_failed(self, repo, run_id):
        self.reruns.append(run_id)
        return self.rerun_ok

    async def upsert_finding(self, repo, fp, title, detail, issue_number):
        row = self.findings.setdefault(fp, {"status": "open", "issue_number": None})
        row.update(title=title, detail=detail, status="open")
        if issue_number is not None:
            row["issue_number"] = issue_number

    async def resolve_finding(self, repo, fp, issue_closed):
        self.findings[fp].update(status="resolved", issue_closed=issue_closed)

    async def open_flaky_tests(self, repo):
        return list(self.flaky)

    def replace(self, old: RunObs, new: RunObs) -> None:
        self.push = [new if r.run_id == old.run_id else r for r in self.push]

    def main_red_files(self) -> list[tuple]:
        return [c for c in self.calls if c[0] == "file" and "ci-main-red" in c[2]]


def _tick(loop: SystemicRedLoop) -> None:
    asyncio.run(loop.tick())


def _kinds(ctx: FakeCtx) -> list[str]:
    return [e["kind"] for e in ctx.events]


def _red_tip(s: MainRedSeams) -> RunObs:
    """A green commit, then SHA_B red on the required check; a second workflow green."""
    s.push = [_push(SHA_A, T0 - 60 * MIN), _push(SHA_A, T0 - 60 * MIN, wf=WF_WEB, job="frontend")]
    red = _push(SHA_B, T0 - 10 * MIN, conclusion="failure")
    s.push += [red, _push(SHA_B, T0 - 10 * MIN, wf=WF_WEB, job="frontend")]
    return red


def _confirm_after_rerun(s: MainRedSeams, loop: SystemicRedLoop, red: RunObs) -> RunObs:
    _tick(loop)  # suspect: re-run requested
    assert s.reruns == [red.run_id]
    again = _rerun(red, "failure")
    s.replace(red, again)
    s.now += 20 * MIN  # past the 15 min grace
    _tick(loop)
    return again


# --- the pure tip verdict -----------------------------------------------------------

def test_tip_verdict_judges_the_newest_sha_and_only_required_checks():
    rollups = frozenset({"ci", "ci-gate"})
    old_red = _push(SHA_A, T0 - 30 * MIN, conclusion="failure")
    tip_ok = _push(SHA_B, T0 - 5 * MIN)
    v = mr.tip_verdict([old_red, tip_ok], required={REQUIRED}, rollups=rollups, now=T0)
    assert (v.status, v.sha) == ("green", SHA_B)

    advisory = _push(SHA_B, T0 - 5 * MIN, wf=WF_WEB, job="nightly-e2e", conclusion="failure")
    v = mr.tip_verdict([tip_ok, advisory], required={REQUIRED}, rollups=rollups, now=T0)
    assert v.status == "green"  # a non-required failure never reds the tip

    red = _push(SHA_C, T0 - 1 * MIN, conclusion="failure")
    v = mr.tip_verdict([tip_ok, red], required={REQUIRED}, rollups=rollups, now=T0)
    assert (v.status, v.sha, v.jobs, v.runs) == ("red", SHA_C, (REQUIRED,), (red.run_id,))

    # No readable required set: every non-rollup job counts.
    v = mr.tip_verdict([tip_ok, advisory], required=set(), rollups=rollups, now=T0)
    assert (v.status, v.jobs) == ("red", ("nightly-e2e",))

    inflight = _push(SHA_C, T0 - 1 * MIN, status="in_progress")
    v = mr.tip_verdict([tip_ok, inflight], required={REQUIRED}, rollups=rollups, now=T0)
    assert v.status == "pending"
    assert mr.tip_verdict([], required={REQUIRED}, rollups=rollups, now=T0).status == "none"


def test_tip_verdict_reports_the_job_behind_a_required_rollup():
    gate = _push(SHA_A, T0 - 5 * MIN, job="ci-gate", conclusion="failure",
                 extra=(_job("pytest (3)", "failure", T0 - 2 * MIN),
                        _job("lint", "success", T0 - 2 * MIN)))
    v = mr.tip_verdict([gate], required={"ci-gate"}, rollups=frozenset({"ci-gate"}), now=T0)
    assert (v.status, v.jobs) == ("red", ("pytest (3)",))
    # A later attempt of the same workflow on the tip supersedes the earlier run.
    later = _push(SHA_A, T0 - 1 * MIN, job="ci-gate")
    v = mr.tip_verdict([gate, later], required={"ci-gate"}, rollups=frozenset({"ci-gate"}),
                       now=T0)
    assert v.status == "green"


# --- detect, flake re-run, dedupe ---------------------------------------------------

def test_red_tip_that_stays_red_after_rerun_gets_one_finding_and_one_fix_session():
    s, ctx = MainRedSeams(), FakeCtx()
    loop = s.loop(ctx)
    red = _red_tip(s)
    _tick(loop)
    st = ctx.states[KEY]
    assert st["first_red_sha"] == SHA_B and st["rerun_requested"] and not st["confirmed"]
    assert s.findings == {} and s.spawns == [] and "main_red_rerun" in _kinds(ctx)
    assert s.branches and set(s.branches) == {"master"}  # the repo's real default branch

    # Re-run still in flight: nothing more happens.
    running = _rerun(red, "", status="in_progress")
    s.replace(red, running)
    s.now += 20 * MIN
    _tick(loop)
    assert s.findings == {} and s.spawns == []

    s.replace(running, _rerun(red, "failure"))
    _tick(loop)
    fp = mr.finding_fingerprint(REPO, SHA_B)
    assert list(s.findings) == [fp] and s.findings[fp]["status"] == "open"
    assert s.findings[fp]["detail"]["jobs"] == [REQUIRED]
    assert s.findings[fp]["detail"]["flaky_tests"] == s.flaky
    (_, number, labels), = s.main_red_files()
    assert labels == ("ci-doctor", "ci-main-red") and s.findings[fp]["issue_number"] == number
    body = s.issues[number]["body"]
    assert SHA_B[:8] in body and "still red" in body and "test_flaky" in body
    assert len(s.spawns) == 1
    repo, origin, prompt = s.spawns[0]
    assert origin == f"{REPO}#main-red:{SHA_B[:12]}"
    assert "fix forward" in prompt and "auto-merge" in prompt and "Revert" in prompt
    assert ctx.states[KEY]["session_id"] == "sess-1"
    assert [n[0] for n in s.notes] == ["ci_systemic_red"]
    assert ctx.cicd_systemic_counts["main_red"] == 1

    # Dedupe: more ticks, and a second commit landing on a still-red tip, join the
    # same episode (first red SHA unchanged): no second finding, issue or session.
    for _ in range(3):
        s.now += 2 * MIN
        _tick(loop)
    s.push.append(_push(SHA_C, s.now - 2 * MIN, conclusion="failure"))
    s.now += 2 * MIN
    _tick(loop)
    assert ctx.states[KEY]["first_red_sha"] == SHA_B and ctx.states[KEY]["tip_sha"] == SHA_C
    assert len(s.findings) == 1 and len(s.main_red_files()) == 1 and len(s.spawns) == 1
    assert len(s.reruns) == 1 and len(s.notes) == 1


def test_flaky_failure_that_passes_on_rerun_produces_no_finding_or_session():
    s, ctx = MainRedSeams(), FakeCtx()
    loop = s.loop(ctx)
    red = _red_tip(s)
    _tick(loop)
    assert s.reruns == [red.run_id]
    s.replace(red, _rerun(red, "success"))
    s.now += 20 * MIN
    _tick(loop)
    assert KEY not in ctx.states and "main_red_flake" in _kinds(ctx)
    assert s.findings == {} and s.spawns == [] and s.main_red_files() == [] and s.notes == []


def test_red_is_not_confirmed_inside_the_grace_period_even_after_the_rerun():
    s, ctx = MainRedSeams(main_red_grace_min=30), FakeCtx()
    loop = s.loop(ctx)
    red = _red_tip(s)
    _tick(loop)
    s.replace(red, _rerun(red, "failure"))
    s.now += 20 * MIN
    _tick(loop)
    assert s.findings == {} and s.spawns == []
    s.now += 11 * MIN
    _tick(loop)
    assert len(s.findings) == 1 and len(s.spawns) == 1


def test_a_rerun_github_refuses_falls_back_to_the_grace_period():
    s, ctx = MainRedSeams(), FakeCtx()
    s.rerun_ok = False
    loop = s.loop(ctx)
    _red_tip(s)
    _tick(loop)
    assert ctx.states[KEY]["rerun"] == {} and s.findings == {}
    s.now += 16 * MIN
    _tick(loop)
    fp = mr.finding_fingerprint(REPO, SHA_B)
    assert s.findings[fp]["detail"]["rerun"] == "unavailable" and len(s.spawns) == 1


def test_a_failing_run_still_in_flight_is_not_rerun_until_it_completes():
    s, ctx = MainRedSeams(), FakeCtx()
    loop = s.loop(ctx)
    partial = _push(SHA_B, T0 - 2 * MIN, status="in_progress",
                    extra=(_job("lint", "failure", T0 - MIN),))
    s.push = [partial]
    s.required = {"lint"}
    _tick(loop)
    assert s.reruns == [] and not ctx.states[KEY]["rerun_requested"]
    done = dataclasses.replace(partial, status="completed", conclusion="failure",
                               jobs=(_job(REQUIRED, "success", T0), partial.jobs[1]))
    s.replace(partial, done)
    _tick(loop)
    assert s.reruns == [partial.run_id]


# --- resolve --------------------------------------------------------------------------

def test_finding_resolves_and_issue_closes_when_the_tip_goes_green():
    s, ctx = MainRedSeams(), FakeCtx()
    loop = s.loop(ctx)
    red = _red_tip(s)
    _confirm_after_rerun(s, loop, red)
    fp = mr.finding_fingerprint(REPO, SHA_B)
    (_, number, _), = s.main_red_files()
    # The fix lands: a new green tip.
    s.push += [_push(SHA_C, s.now - MIN), _push(SHA_C, s.now - MIN, wf=WF_WEB, job="frontend")]
    s.now += 6 * MIN
    _tick(loop)
    assert KEY not in ctx.states and "main_red_cleared" in _kinds(ctx)
    assert s.findings[fp] == {**s.findings[fp], "status": "resolved", "issue_closed": True}
    assert s.issues[number]["state"] == "closed"
    assert ("comment", number) == s.calls[-2][:2]
    assert [n[1] for n in s.notes][-1].endswith("master green")
    assert ctx.cicd_systemic_counts["main_red"] == 0


def test_a_new_red_after_recovery_is_a_new_episode():
    s, ctx = MainRedSeams(), FakeCtx()
    loop = s.loop(ctx)
    red = _red_tip(s)
    _confirm_after_rerun(s, loop, red)
    s.push.append(_push(SHA_C, s.now - MIN, wf=WF_CI))
    s.push.append(_push(SHA_C, s.now - MIN, wf=WF_WEB, job="frontend"))
    s.now += 6 * MIN
    _tick(loop)
    sha_d = "d" * 40
    red2 = _push(sha_d, s.now - MIN, conclusion="failure")
    s.push.append(red2)
    s.now += 6 * MIN
    _confirm_after_rerun_from(s, loop, red2)
    assert ctx.states[KEY]["first_red_sha"] == sha_d
    assert len(s.findings) == 2 and len(s.spawns) == 2


def _confirm_after_rerun_from(s: MainRedSeams, loop: SystemicRedLoop, red: RunObs) -> None:
    before = len(s.reruns)
    _tick(loop)
    assert s.reruns[before:] == [red.run_id]
    s.replace(red, _rerun(red, "failure", at=s.now))
    s.now += 40 * MIN
    _tick(loop)


# --- propose vs correct, caps, knobs ------------------------------------------------

def test_propose_mode_records_and_alerts_but_never_reruns_or_dispatches():
    s, ctx = MainRedSeams(mode="propose"), FakeCtx()
    loop = s.loop(ctx)
    _red_tip(s)
    _tick(loop)
    assert s.reruns == [] and s.findings == {}
    s.now += 16 * MIN
    _tick(loop)
    fp = mr.finding_fingerprint(REPO, SHA_B)
    assert s.findings[fp]["detail"]["rerun"] == "skipped"
    assert len(s.main_red_files()) == 1 and len(s.notes) == 1
    assert "propose mode" in s.notes[0][2]
    assert s.spawns == [] and s.reruns == []


def test_correct_mode_with_dispatch_off_records_without_a_session():
    s, ctx = MainRedSeams(main_red_dispatch_fix=False), FakeCtx()
    loop = s.loop(ctx)
    _confirm_after_rerun(s, loop, _red_tip(s))
    assert len(s.findings) == 1 and s.spawns == []


def test_daily_fix_session_cap_is_shared_with_systemic_dispatch():
    s, ctx = MainRedSeams(systemic_max_fix_sessions_per_day=1), FakeCtx()
    day = asyncio.run(_day_key(s.now))
    ctx.states[f"systemic-dispatch:{REPO}:{day}"] = {"count": 1}
    loop = s.loop(ctx)
    _confirm_after_rerun(s, loop, _red_tip(s))
    assert len(s.findings) == 1 and s.spawns == []


async def _day_key(now: float) -> str:
    import time
    return time.strftime("%Y-%m-%d", time.gmtime(now))


def test_detect_off_opens_nothing():
    s, ctx = MainRedSeams(main_red_detect=False), FakeCtx()
    loop = s.loop(ctx)
    _red_tip(s)
    for _ in range(3):
        _tick(loop)
        s.now += 20 * MIN
    assert KEY not in ctx.states and s.reruns == [] and s.findings == {}


def test_failed_issue_filing_retries_without_a_second_finding_or_session():
    s, ctx = MainRedSeams(), FakeCtx()
    s.fail_file = True
    loop = s.loop(ctx)
    _confirm_after_rerun(s, loop, _red_tip(s))
    assert s.main_red_files() == [] and len(s.findings) == 1 and len(s.spawns) == 1
    s.fail_file = False
    s.now += 2 * MIN
    _tick(loop)
    (_, number, _), = s.main_red_files()
    fp = mr.finding_fingerprint(REPO, SHA_B)
    assert s.findings[fp]["issue_number"] == number and len(s.spawns) == 1


# --- no double-up with the merge-queue systemic path ---------------------------------

def test_skips_when_a_systemic_incident_already_owns_the_job():
    s, ctx = MainRedSeams(), FakeCtx()
    ctx.states[f"systemic:{REPO}:abc123"] = {"job": REQUIRED, "class": "main_regression",
                                              "opened_ts": T0 - 30 * MIN}
    loop = s.loop(ctx)
    loop._open = _no_open  # type: ignore[method-assign]  # keep the seeded row as is
    loop._live = _no_live  # type: ignore[method-assign]
    _red_tip(s)
    for _ in range(3):
        _tick(loop)
        s.now += 20 * MIN
    assert ctx.states[KEY]["systemic_skip"] is True
    assert s.reruns == [] and s.findings == {} and s.spawns == []
    assert _kinds(ctx).count("main_red_systemic_skip") == 1


def test_a_systemic_incident_on_another_job_does_not_suppress_main_red():
    s, ctx = MainRedSeams(), FakeCtx()
    ctx.states[f"systemic:{REPO}:abc123"] = {"job": "security: audit", "class": "external_feed",
                                              "opened_ts": T0 - 30 * MIN}
    loop = s.loop(ctx)
    loop._open = _no_open  # type: ignore[method-assign]
    loop._live = _no_live  # type: ignore[method-assign]
    _confirm_after_rerun(s, loop, _red_tip(s))
    assert len(s.findings) == 1 and len(s.spawns) == 1


async def _no_open(*a, **k):
    return None


async def _no_live(*a, **k):
    return None


# --- the CiFinding store --------------------------------------------------------------

def test_finding_store_round_trip_and_the_doctor_never_auto_resolves_it(tmp_path):
    from server.automations.cicd_doctor import CicdDoctorLoop
    from server.automations.context import AutomationContext
    from server.db import db_session, init_db
    from server.db.models import CiFinding

    async def run():
        await init_db(f"sqlite+aiosqlite:///{tmp_path}/t.db")
        fp = mr.finding_fingerprint("o/r", SHA_B)
        async with db_session() as db:
            db.add(CiFinding(repo="o/r", kind="flaky_test", status="open",
                             fingerprint="flaky_test:o/r:t::flaky", title="flaky"))
        assert await mr.open_flaky_tests("o/r") == ["t::flaky"]
        await mr.upsert_finding("o/r", fp, "CI red on master", {"jobs": ["x"]}, None)
        await mr.upsert_finding("o/r", fp, "CI red on master", {"jobs": ["x"]}, 77)

        # The doctor's 900 s reconcile sees no main_red in its fresh analysis; it must
        # leave the loop-owned row open (and the card must not offer "File issue").
        ctx = AutomationContext("cicd-doctor")
        doctor = CicdDoctorLoop(
            ctx, read_config=None, list_repos=None, fetch_runs=None,  # type: ignore[arg-type]
            fetch_jobs=None, fetch_junit=None, fetch_repo_meta=None,  # type: ignore[arg-type]
            fetch_workflows=None, clock=lambda: T0, run=_no_gh)  # type: ignore[arg-type]
        await doctor._reconcile("o/r", [], {"file_issues": True})
        async with db_session() as db:
            row = (await db.execute(select(CiFinding).where(
                CiFinding.fingerprint == fp))).scalar_one()
            assert (row.kind, row.status, row.issue_number) == ("main_red", "open", 77)

        await mr.resolve_finding("o/r", fp, True)
        async with db_session() as db:
            row = (await db.execute(select(CiFinding).where(
                CiFinding.fingerprint == fp))).scalar_one()
            assert (row.status, row.issue_closed) == ("resolved", True)
    asyncio.run(run())


def _no_gh(args, *a, **k):
    import subprocess
    return subprocess.CompletedProcess(args, 0, json.dumps({}), "")


def test_card_file_issue_query_excludes_loop_owned_kinds():
    from server.automations.cicd.findings import LOOP_OWNED_KINDS, NON_ACTIONABLE_KINDS
    assert mr.KIND in LOOP_OWNED_KINDS and not (LOOP_OWNED_KINDS & NON_ACTIONABLE_KINDS)
