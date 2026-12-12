"""Red scheduled / non-PR workflow runs (#3745): CI/CD Doctor watches nightly
(``schedule``), ``workflow_dispatch`` and other non-PR runs no other loop sees.

These drive the per-workflow episode machine in ``SystemicRedLoop`` (detect, flake
re-run, grace, one finding / issue / fix session per episode, dedupe across ticks, the
shared daily cap, auto-resolve on the next green run) over the main-red test seams,
plus the pure verdict and the CiFinding store round trip.
"""
from __future__ import annotations

import asyncio
import dataclasses
import time

from sqlalchemy import select

from server.automations.cicd import scheduled_red as sr
from server.automations.cicd.systemic import RunObs
from server.automations.cicd.systemic_loop import SystemicRedLoop
from server.tests.test_cicd_main_red import MIN, REPO, T0, MainRedSeams, _job, _rerun
from server.tests.test_cicd_systemic_loop import FakeCtx

WF_NIGHTLY, WF_RELEASE = 41, 42
NIGHTLY = "Nightly build"
DAY = 24 * 60 * MIN
KEY = sr.state_key(REPO, WF_NIGHTLY, "master")

_ids = iter(range(50_000_000, 60_000_000))


def _run(created: float, conclusion: str = "failure", *, wf: int = WF_NIGHTLY,
         name: str = NIGHTLY, event: str = "schedule", branch: str = "master",
         status: str = "completed", job: str = "e2e") -> RunObs:
    return RunObs(run_id=next(_ids), workflow_id=wf, event=event, head_branch=branch,
                  head_sha=f"{next(_ids):040x}", created_ts=created, status=status,
                  conclusion=conclusion if status == "completed" else "",
                  jobs=(_job(job, conclusion, created + MIN, status=status),),
                  workflow_name=name)


class SchedSeams(MainRedSeams):
    """Main-red seams plus a pool of non-PR runs, served per event."""

    def __init__(self, mode: str = "correct", **config):
        super().__init__(mode, **config)
        self.sched: list[RunObs] = []
        self.sched_fetches: list[tuple[str, str | None]] = []

    async def fetch_runs(self, repo, event, since, branch):
        if event == "merge_group" or (event == "push" and branch is not None):
            return await super().fetch_runs(repo, event, since, branch)
        self.sched_fetches.append((event, branch))
        if self.fail_fetch:
            raise RuntimeError("gh down")
        return [r for r in self.sched if r.event == event and since <= r.created_ts <= self.now]

    def replace(self, old: RunObs, new: RunObs) -> None:  # type: ignore[override]
        self.sched = [new if r.run_id == old.run_id else r for r in self.sched]

    def files(self) -> list[tuple]:
        return [c for c in self.calls if c[0] == "file" and "ci-scheduled-red" in c[2]]


def _tick(loop: SystemicRedLoop) -> None:
    asyncio.run(loop.tick())


def _kinds(ctx: FakeCtx) -> list[str]:
    return [e["kind"] for e in ctx.events]


def _red_nightly(s: SchedSeams) -> RunObs:
    """Last night's nightly green, tonight's red."""
    red = _run(T0 - 30 * MIN)
    s.sched = [_run(T0 - DAY, "success"), red]
    return red


def _confirm(s: SchedSeams, loop: SystemicRedLoop, red: RunObs) -> RunObs:
    _tick(loop)  # suspect: re-run requested
    assert s.reruns[-1] == red.run_id
    again = _rerun(red, "failure")
    s.replace(red, again)
    s.now += 20 * MIN  # past the 15 min grace
    _tick(loop)
    return again


# --- the pure verdict ---------------------------------------------------------------

def test_verdict_judges_each_workflow_by_its_latest_conclusive_run():
    green, red1, red2 = _run(T0 - 3 * DAY, "success"), _run(T0 - 2 * DAY), _run(T0 - DAY)
    cancelled = _run(T0 - 1 * MIN, "cancelled")
    other = _run(T0 - DAY, "success", wf=WF_RELEASE, name="Release")
    v = sr.verdicts([green, red1, red2, cancelled, other])
    nightly = v[(WF_NIGHTLY, "master")]
    assert nightly.status == "red" and nightly.run == red2 and nightly.name == NIGHTLY
    assert [r.run_id for r in nightly.streak] == [red2.run_id, red1.run_id]  # first red last
    assert nightly.jobs == ("e2e",) and v[(WF_RELEASE, "master")].status == "green"

    inflight = _run(T0, status="in_progress")
    assert sr.verdicts([red2, inflight])[(WF_NIGHTLY, "master")].status == "pending"
    assert sr.verdicts([red2, _run(T0, "success")])[(WF_NIGHTLY, "master")].status == "green"
    # The same workflow on another branch is its own episode.
    v = sr.verdicts([red2, _run(T0, "success", branch="release/1")])
    assert v[(WF_NIGHTLY, "master")].status == "red"


def test_eligible_events_and_filters():
    sched = _run(T0)
    main_push = _run(T0, event="push")
    side_push = _run(T0, event="push", branch="feature/x")
    pr = _run(T0, event="pull_request", branch="feature/x")
    events = sr.parse_events("schedule, push,pull_request,merge_group,schedule")
    assert events == ("schedule", "push")
    got = sr.eligible([sched, main_push, side_push, pr], events=events, default_branch="master")
    assert got == [sched, side_push]  # the default branch's pushes are main_red's
    assert sr.parse_events(["workflow_dispatch"]) == ("workflow_dispatch",)
    assert sr.workflow_pattern("").search("anything")
    assert sr.workflow_pattern("^Nightly").search(NIGHTLY)
    assert sr.workflow_pattern("([") is None  # invalid: matches nothing, never everything


# --- detect, flake re-run, grace, dedupe -----------------------------------------

def test_red_nightly_gets_one_finding_issue_and_fix_session_after_rerun_and_grace():
    s, ctx = SchedSeams(), FakeCtx()
    loop = s.loop(ctx)
    red = _red_nightly(s)
    _tick(loop)
    st = ctx.states[KEY]
    assert st["first_red_run"] == red.run_id and st["rerun_requested"] and not st["confirmed"]
    assert "scheduled_red_rerun" in _kinds(ctx) and s.findings == {} and s.spawns == []
    assert set(s.sched_fetches) == {("schedule", None), ("workflow_dispatch", None)}

    # Re-run in flight: nothing more happens.
    s.replace(red, _rerun(red, "", status="in_progress"))
    s.now += 20 * MIN
    _tick(loop)
    assert s.findings == {} and s.spawns == []

    s.replace(red, _rerun(red, "failure"))
    _tick(loop)
    fp = sr.finding_fingerprint(REPO, ctx.states[KEY])
    assert fp == f"scheduled_red:{REPO}:{WF_NIGHTLY}:master:{red.run_id}"
    assert list(s.findings) == [fp]
    detail = s.findings[fp]["detail"]
    assert detail["workflow"] == NIGHTLY and detail["run_id"] == red.run_id
    assert detail["first_red_run"] == red.run_id and detail["consecutive_red"] == 1
    assert detail["jobs"] == ["e2e"] and detail["sha"] == red.head_sha
    assert detail["run_url"].endswith(f"/actions/runs/{red.run_id}")
    (_, number, labels), = s.files()
    assert labels == ("ci-doctor", "ci-scheduled-red") and s.findings[fp]["issue_number"] == number
    assert NIGHTLY in s.issues[number]["title"] and "still red" in s.issues[number]["body"]
    (repo, origin, prompt), = s.spawns
    assert origin == f"{REPO}#scheduled-red:{WF_NIGHTLY}:{red.run_id}"
    assert NIGHTLY in prompt and "auto-merge" in prompt and "UNTRUSTED" in prompt
    assert ctx.cicd_systemic_counts["scheduled_red"] == 1
    assert [n[0] for n in s.notes] == ["ci_systemic_red"]

    # Dedupe: more ticks and another red nightly join the same episode.
    for _ in range(3):
        s.now += 5 * MIN
        _tick(loop)
    s.now += DAY
    s.sched.append(_run(s.now - 30 * MIN))
    _tick(loop)
    st = ctx.states[KEY]
    assert st["first_red_run"] == red.run_id and st["consecutive_red"] == 2
    assert len(s.findings) == 1 and len(s.files()) == 1 and len(s.spawns) == 1
    assert len(s.reruns) == 1 and len(s.notes) == 1


def test_a_flake_the_rerun_clears_leaves_no_trace():
    s, ctx = SchedSeams(), FakeCtx()
    loop = s.loop(ctx)
    red = _red_nightly(s)
    _tick(loop)
    s.replace(red, _rerun(red, "success"))
    s.now += 20 * MIN
    _tick(loop)
    assert KEY not in ctx.states and "scheduled_red_flake" in _kinds(ctx)
    assert s.findings == {} and s.spawns == [] and s.files() == [] and s.notes == []


def test_not_confirmed_inside_the_grace_period():
    s, ctx = SchedSeams(scheduled_red_grace_min=60), FakeCtx()
    loop = s.loop(ctx)
    red = _red_nightly(s)
    _tick(loop)
    s.replace(red, _rerun(red, "failure"))
    s.now += 30 * MIN
    _tick(loop)
    assert s.findings == {} and s.spawns == []
    s.now += 31 * MIN
    _tick(loop)
    assert len(s.findings) == 1 and len(s.spawns) == 1


def test_a_refused_rerun_falls_back_to_the_grace_period():
    s, ctx = SchedSeams(), FakeCtx()
    s.rerun_ok = False
    loop = s.loop(ctx)
    _red_nightly(s)
    _tick(loop)
    s.now += 20 * MIN
    _tick(loop)
    (fp, row), = s.findings.items()
    assert row["detail"]["rerun"] == "unavailable" and len(s.spawns) == 1


# --- resolution -------------------------------------------------------------------

def test_finding_resolves_and_issue_closes_on_the_next_green_run():
    s, ctx = SchedSeams(), FakeCtx()
    loop = s.loop(ctx)
    _confirm(s, loop, _red_nightly(s))
    (fp, _), = s.findings.items()
    (_, number, _), = s.files()
    s.now += DAY
    s.sched.append(_run(s.now - 30 * MIN, "success"))
    _tick(loop)
    assert s.findings[fp]["status"] == "resolved" and s.findings[fp]["issue_closed"] is True
    assert s.issues[number]["state"] == "closed" and KEY not in ctx.states
    assert "scheduled_red_cleared" in _kinds(ctx) and ctx.cicd_systemic_counts["scheduled_red"] == 0
    assert any(c[0] == "comment" and c[1] == number and "Recovered" in c[2] for c in s.calls)
    assert s.notes[-1][1].endswith("green")

    # A new red later is a new episode with its own finding and session.
    s.now += DAY
    red2 = _run(s.now - 30 * MIN)
    s.sched.append(red2)
    _confirm(s, loop, red2)
    assert len(s.findings) == 2 and len(s.spawns) == 2 and len(s.files()) == 2


# --- modes, caps, knobs -----------------------------------------------------------

def test_propose_mode_records_and_alerts_but_never_reruns_or_dispatches():
    s, ctx = SchedSeams("propose"), FakeCtx()
    loop = s.loop(ctx)
    _red_nightly(s)
    _tick(loop)
    s.now += 20 * MIN
    _tick(loop)
    assert s.reruns == [] and s.spawns == [] and len(s.findings) == 1 and len(s.files()) == 1
    assert "propose mode" in s.notes[0][2]


def test_dispatch_off_records_without_a_session():
    s, ctx = SchedSeams(scheduled_red_dispatch_fix=False), FakeCtx()
    loop = s.loop(ctx)
    _confirm(s, loop, _red_nightly(s))
    assert len(s.findings) == 1 and s.spawns == []


def test_daily_cap_is_shared_and_never_exceeded():
    s, ctx = SchedSeams(systemic_max_fix_sessions_per_day=1), FakeCtx()
    loop = s.loop(ctx)
    day = time.strftime("%Y-%m-%d", time.gmtime(s.now))
    # Two workflows red at once: the cap of one allows exactly one fix session.
    s.sched = [_run(T0 - 30 * MIN), _run(T0 - 30 * MIN, wf=WF_RELEASE, name="Release")]
    _tick(loop)
    for r in list(s.sched):
        s.replace(r, _rerun(r, "failure"))
    s.now += 20 * MIN
    _tick(loop)
    _tick(loop)
    assert len(s.findings) == 2 and len(s.spawns) == 1
    assert ctx.states[f"systemic-dispatch:{REPO}:{day}"] == {"count": 1}


def test_cap_already_spent_by_systemic_dispatch_blocks_the_session():
    s, ctx = SchedSeams(systemic_max_fix_sessions_per_day=1), FakeCtx()
    ctx.states[f"systemic-dispatch:{REPO}:{time.strftime('%Y-%m-%d', time.gmtime(T0))}"] = \
        {"count": 1}
    loop = s.loop(ctx)
    _confirm(s, loop, _red_nightly(s))
    assert len(s.findings) == 1 and s.spawns == []


def test_detect_off_opens_nothing_and_reads_nothing():
    s, ctx = SchedSeams(scheduled_red_detect=False), FakeCtx()
    loop = s.loop(ctx)
    _red_nightly(s)
    for _ in range(3):
        _tick(loop)
        s.now += 20 * MIN
    assert KEY not in ctx.states and s.reruns == [] and s.sched_fetches == []


def test_workflow_filter_and_events_knobs():
    s, ctx = SchedSeams(scheduled_red_workflows="^Release$",
                        scheduled_red_events="repository_dispatch,push"), FakeCtx()
    loop = s.loop(ctx)
    s.sched = [_run(T0 - 30 * MIN, event="repository_dispatch"),  # Nightly: filtered out
               _run(T0 - 30 * MIN, event="push", branch="release/2", wf=WF_RELEASE,
                    name="Release"),
               _run(T0 - 30 * MIN, event="schedule", wf=WF_RELEASE, name="Release",
                    branch="other")]  # schedule not watched
    _tick(loop)
    assert set(s.sched_fetches) == {("repository_dispatch", None), ("push", None)}
    assert list(ctx.states) == [sr.state_key(REPO, WF_RELEASE, "release/2")]


def test_a_failed_read_changes_nothing():
    s, ctx = SchedSeams(), FakeCtx()
    loop = s.loop(ctx)
    _confirm(s, loop, _red_nightly(s))
    before = dict(ctx.states[KEY])
    s.fail_fetch = True
    s.now += DAY
    _tick(loop)
    assert ctx.states[KEY] == before


# --- the finding store --------------------------------------------------------------

def test_store_round_trip_keeps_the_kind_and_the_doctor_never_auto_resolves_it(tmp_path):
    from server.automations.cicd import main_red as mr
    from server.automations.cicd.findings import LOOP_OWNED_KINDS
    from server.automations.cicd_doctor import CicdDoctorLoop
    from server.automations.context import AutomationContext
    from server.db import db_session, init_db
    from server.db.models import CiFinding
    from server.tests.test_cicd_main_red import _no_gh

    assert sr.KIND in LOOP_OWNED_KINDS

    async def run():
        await init_db(f"sqlite+aiosqlite:///{tmp_path}/t.db")
        fp = sr.finding_fingerprint("o/r", {"workflow_id": 7, "branch": "main",
                                            "first_red_run": 99})
        await mr.upsert_finding("o/r", fp, "Workflow red", {"workflow": "Nightly"}, 12)
        ctx = AutomationContext("cicd-doctor")
        doctor = CicdDoctorLoop(
            ctx, read_config=None, list_repos=None, fetch_runs=None,  # type: ignore[arg-type]
            fetch_jobs=None, fetch_junit=None, fetch_repo_meta=None,  # type: ignore[arg-type]
            fetch_workflows=None, clock=lambda: T0, run=_no_gh)  # type: ignore[arg-type]
        await doctor._reconcile("o/r", [], {"file_issues": True})
        async with db_session() as db:
            row = (await db.execute(select(CiFinding).where(
                CiFinding.fingerprint == fp))).scalar_one()
            assert (row.kind, row.status, row.issue_number) == ("scheduled_red", "open", 12)
        await mr.resolve_finding("o/r", fp, True)
        async with db_session() as db:
            row = (await db.execute(select(CiFinding).where(
                CiFinding.fingerprint == fp))).scalar_one()
            assert row.status == "resolved"
    asyncio.run(run())


def test_config_schema_carries_every_scheduled_red_default():
    from server.automations.cicd.systemic_loop import DEFAULTS
    from server.automations.cicd_doctor import CicdDoctor
    fields = {f.key: f for f in CicdDoctor.config_schema}
    for key, value in DEFAULTS.items():
        if key.startswith("scheduled_red_"):
            assert fields[key].default == value, key


def test_dataclass_default_keeps_old_runobs_constructors_working():
    r = RunObs(run_id=1, workflow_id=2, event="schedule", head_branch="main", head_sha="a",
               created_ts=0.0, status="completed", conclusion="success", jobs=())
    assert r.workflow_name == "" and dataclasses.replace(r, workflow_name="x").workflow_name
    assert sr.verdicts([r])[(2, "main")].name == "workflow 2"
