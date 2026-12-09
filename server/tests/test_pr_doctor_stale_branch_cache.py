"""PR Doctor must not judge a PR on a per-branch snapshot nobody refreshes (#3731).

After #3723/#3724 went live, two cairnea/KinDash PRs still got nothing from PR
Doctor (2026-12-09). Both were Backlog Runner work handed to PR Doctor, whose fix
session was the only session ever naming the PR branch:

* #22620 — the fix session pushed a new head and ended. On that head an advisory
  check failed while ``affected unit+server`` and the required ``ci-gate`` kept
  running (the #3723 wedged-red shape). No event, no dispatch.
* #22628 — the fix session pushed a new head and ended; that head then failed
  outright. Never detected, and absent from the actionable list.

Once the session was archived and deleted, nothing named the branch, so the
per-branch poller stopped polling it — but its last snapshot (the new head, CI
just starting, so ``blocked``) stayed in the cache and ``_pr_doctor_info_for``
read it ahead of the fresh population copy. These tests drive the REAL
``PrStatusPoller`` through that sequence and the real sweep, ownership SQL and
actionable list on top.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import pytest

from server.github.pr_poller import PrStatusPoller
from server.github.pr_status import parse_pr_response
from server.tests.test_pr_doctor_step import (
    _install_spawn_recorder, _live, _set_mode, _stop_repair,
)
from server.tests.test_pr_doctor_step import github_identity as github_identity  # noqa: F401
from server.tests.test_pr_doctor_sweep import _build_orch, _init_pr_doctor_db

pytestmark = pytest.mark.usefixtures("pr_authors_trusted")

REPO, BRANCH, NUMBER = "o/r", "settings/one-page-week-start-family-tz", 7
TARGET = f"{REPO}#{NUMBER}"


def _ago(minutes: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat().replace(
        "+00:00", "Z")


def _check(name: str, conclusion: str | None, *, started: int, completed: int | None = None):
    return {"__typename": "CheckRun", "name": name, "conclusion": conclusion,
            "startedAt": _ago(started),
            "completedAt": _ago(completed) if completed is not None else None}


@dataclass
class _Head:
    """One GitHub snapshot of the PR: what a GraphQL ``pullRequests`` node carries."""
    sha: str
    rollup: str
    checks: list[dict] = field(default_factory=list)
    merge_state: str = "BLOCKED"

    def node(self) -> dict:
        return {
            "number": NUMBER, "url": f"https://github.com/{REPO}/pull/{NUMBER}",
            "title": "settings: one page per setting", "state": "OPEN", "isDraft": False,
            "updatedAt": _ago(1), "headRefName": BRANCH, "headRefOid": self.sha,
            "mergeStateStatus": self.merge_state, "mergeable": "MERGEABLE",
            "autoMergeRequest": {"enabledAt": _ago(120)},
            "commits": {"nodes": [{"commit": {"statusCheckRollup": {
                "state": self.rollup, "contexts": {"nodes": self.checks}}}}]},
        }

    def info(self):
        (info,) = parse_pr_response(
            {"data": {"r0": {"pullRequests": {"nodes": [self.node()]}}}},
            [(REPO, BRANCH)]).values()
        return info


class _GitHub:
    """The one PR as GitHub reports it now; both pollers read it."""

    def __init__(self, head: _Head):
        self.head = head

    def query(self, pairs):
        return {"data": {f"r{i}": {"pullRequests": {"nodes": [self.head.node()]}}
                         for i, (_repo, br) in enumerate(pairs) if br == BRANCH}}


class _Population:
    def __init__(self, gh: _GitHub):
        self._gh = gh

    def all(self):
        return {REPO: (self._gh.head.info(),)}

    def cached(self, repo: str):
        return self.all().get(repo, ())


# The head the Backlog Runner's implementation left behind: CI red, PR Doctor fixes it.
OLD = _Head("daa5e77", "FAILURE", [
    _check("pr-affected-tests / test: affected unit+server", "FAILURE",
           started=90, completed=70),
    _check("ci-gate", "FAILURE", started=95, completed=65),
])
# The fix session's push, as the poller saw it the moment the session ended.
NEW_STARTING = _Head("2e7df52", "PENDING", [
    _check("pr-affected-tests / test: affected unit+server", None, started=58),
    _check("ci-gate", None, started=60),
])


async def _setup(monkeypatch, tmp_path):
    await _init_pr_doctor_db(tmp_path)
    await _set_mode(monkeypatch, "auto")
    gh = _GitHub(OLD)
    orch = _build_orch(cache={}, pairs=[], records={}, drivers={}, population=None)
    orch._pr_poller = PrStatusPoller(query_fn=gh.query)  # type: ignore[assignment]
    orch._pr_population = _Population(gh)  # type: ignore[assignment]
    spawns: list[dict] = []
    _install_spawn_recorder(orch, spawns)
    return orch, gh, spawns


async def _cycle(orch, pairs) -> None:
    """One production poll cycle: the per-branch poll over *pairs*, then the sweep."""
    async def _pairs():
        return list(pairs)

    orch._pr_pairs = _pairs  # type: ignore[method-assign]
    await orch._pr_poller.poll_cycle(list(pairs))
    await orch._pr_doctor_sweep()


async def _fix_session_pushed_and_ended(orch, gh, spawns) -> None:
    """PR Doctor fixes OLD; its session (the only one naming the branch) pushes
    NEW, is polled once more, then ends and is deleted."""
    session_pair = [(REPO, BRANCH)]
    _live(orch, OLD.info())
    await _cycle(orch, session_pair)
    assert [s["origin_ref"] for s in spawns] == [TARGET]
    gh.head = NEW_STARTING
    await _cycle(orch, session_pair)
    await _stop_repair(orch, TARGET)


@pytest.mark.asyncio
async def test_22620_wedged_red_on_the_fix_sessions_new_head_is_dispatched(monkeypatch, tmp_path):
    orch, gh, spawns = await _setup(monkeypatch, tmp_path)
    await _fix_session_pushed_and_ended(orch, gh, spawns)

    # The new head an hour later: an advisory check failed while the slow job and
    # the required gate are still running (#3723's wedged-red shape).
    wedged = _Head("2e7df52", "PENDING", [
        _check("mobile-checks / mobile: tsc+jest (advisory)", "FAILURE",
               started=60, completed=50),
        _check("pr-affected-tests / test: affected unit+server", None, started=61),
        _check("ci-gate", None, started=79),
    ])
    gh.head = wedged
    _live(orch, wedged.info())
    await _cycle(orch, [])  # no session names the branch any more

    info = orch._pr_doctor_info_for(REPO, BRANCH)
    assert (info.head_sha, info.checks) == ("2e7df52", "pending")
    assert len(spawns) == 2
    assert spawns[1]["origin_ref"] == TARGET
    st = await orch._pr_doctor_ctx.get_target_state(TARGET)
    assert st["acted_heads"]["failing_ci"] == "2e7df52"
    assert st["total_attempts"] == 2


@pytest.mark.asyncio
async def test_22628_failure_on_the_fix_sessions_new_head_is_detected_and_listed(
        monkeypatch, tmp_path):
    orch, gh, spawns = await _setup(monkeypatch, tmp_path)
    await _fix_session_pushed_and_ended(orch, gh, spawns)

    failed = _Head("97f7d0e", "FAILURE", [
        _check("pr-affected-tests / test: affected unit+server", "FAILURE",
               started=95, completed=55),
        _check("ci-gate", "FAILURE", started=99, completed=25),
    ])
    gh.head = failed

    # Before any dispatch: the actionable list reads the same resolve as the sweep.
    async def _no_pairs():
        return []

    orch._pr_pairs = _no_pairs  # type: ignore[method-assign]
    await orch._pr_poller.poll_cycle([])
    items = await orch.automation_actionable("pr-doctor")
    assert [(i["id"], i["actions"][0]["kind"]) for i in items] == [(TARGET, "failing_ci")]

    _live(orch, failed.info())
    await orch._pr_doctor_sweep()
    assert len(spawns) == 2
    st = await orch._pr_doctor_ctx.get_target_state(TARGET)
    assert st["acted_heads"]["failing_ci"] == "97f7d0e"
