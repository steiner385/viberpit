"""PR Doctor on wedged CI (#3723).

Two shapes from cairnea/KinDash on 2026-12-09:

* #22521 — integration shards failed while another job kept running, so GitHub's
  rollup read PENDING; PR Doctor saw "blocked" and never acted. A definite failure
  now dispatches the failing_ci fix without waiting for the slow sibling.
* #22578 — ``stuck_checks`` warned once and then nothing happened for 3+ hours.
  The step now cancels and re-runs the stuck workflow runs, at most
  ``max_stuck_reruns`` times per head, then spawns a session to investigate.

Both appear in the actionable list. Drives ``_pr_doctor_step`` with the real
ownership/state SQL and a recorded ``gh api`` boundary.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import types
from datetime import datetime, timedelta, timezone

import pytest

from server.github.pr_status import CheckDetail
from server.tests.test_pr_doctor_step import (
    _build_orch, _init_pr_doctor_db, _install_spawn_recorder, _live, _pr, _pr_pairs_stub,
    _set_mode,
)
from server.tests.test_pr_doctor_step import github_identity as github_identity  # noqa: F401

pytestmark = pytest.mark.usefixtures("pr_authors_trusted")

TARGET = "o/r#7"


def _ago(minutes: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat().replace(
        "+00:00", "Z")


def _wedged_red(head="sha1"):
    """KinDash#22521: shards red, a sibling and the required gate still running."""
    return dataclasses.replace(
        _pr(checks="pending", head_sha=head, merge_state_status="BLOCKED"),
        checks_detail=(
            CheckDetail("integration-tests / test: integration (1/2)", "failure",
                        completed_at=_ago(30)),
            CheckDetail("pr-affected-tests / test: affected unit+server", "pending",
                        started_at=_ago(40)),
            CheckDetail("ci-gate", "pending", started_at=_ago(45)),
        ))


def _stuck(head="sha1"):
    """KinDash#22578: a check that started hours ago and never reported."""
    return dataclasses.replace(
        _pr(checks="pending", head_sha=head, merge_state_status="BLOCKED"),
        checks_detail=(
            CheckDetail("unit", "success", completed_at=_ago(200)),
            CheckDetail("pr-affected-tests / test: affected unit+server", "pending",
                        started_at=_ago(19 * 60)),
            CheckDetail("ci-gate", "pending", started_at=_ago(19 * 60)),
        ))


class _GitHub:
    """A recorded ``gh api`` boundary for the Actions runs endpoints."""

    def __init__(self, runs, *, completes_after_polls=0, rerun_rc=0):
        self.runs = runs
        self.calls: list[list[str]] = []
        self._polls = completes_after_polls
        self._rerun_rc = rerun_rc

    async def __call__(self, repo, args):
        self.calls.append(list(args))
        last = args[-1]
        if "actions/runs?head_sha=" in last:
            return types.SimpleNamespace(returncode=0, stdout=json.dumps({"workflow_runs": self.runs}))
        if last.endswith("/rerun"):
            return types.SimpleNamespace(returncode=self._rerun_rc, stdout="")
        if last.endswith(("/cancel", "/force-cancel")):
            return types.SimpleNamespace(returncode=0, stdout="")
        # GET a single run while waiting for its cancel to land.
        self._polls -= 1
        status = "completed" if self._polls < 0 else "in_progress"
        return types.SimpleNamespace(returncode=0, stdout=json.dumps({"status": status}))

    def verbs(self) -> list[str]:
        return [a[-1].rsplit("/", 1)[-1] for a in self.calls if a[:2] == ["-X", "POST"]]


def _stuck_runs():
    return [
        {"id": 101, "workflow_id": 1, "status": "in_progress", "run_started_at": _ago(19 * 60)},
        {"id": 102, "workflow_id": 2, "status": "in_progress", "run_started_at": _ago(19 * 60)},
        {"id": 103, "workflow_id": 3, "status": "completed", "conclusion": "success",
         "updated_at": _ago(200)},
    ]


async def _settle(orch) -> None:
    tasks = list(getattr(orch, "_bg_tasks", ()) or ())
    if tasks:
        await asyncio.gather(*tasks)


def _wire(orch, gh) -> None:
    orch._pr_doctor_gh_api = gh  # type: ignore[method-assign]
    orch._STUCK_POLL_S = 0
    orch._STUCK_CANCEL_WAIT_S = 0


async def _age_last_rerun(orch, minutes=30) -> None:
    """Move the recorded re-run past the cooldown, as the next sweep hours later sees it."""
    st = await orch._pr_doctor_ctx.get_target_state(TARGET)
    rec = dict(st["stuck_reruns"])
    rec["at"] = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    await orch._pr_doctor_ctx.set_target_state(TARGET, {**st, "stuck_reruns": rec})


# --- 1. definite failure beside a running check --------------------------------


@pytest.mark.asyncio
async def test_definite_failure_dispatches_failing_ci_while_siblings_still_run(monkeypatch, tmp_path):
    from server.sessions.pr_fix import build_pr_fix_prompt
    await _init_pr_doctor_db(tmp_path)
    await _set_mode(monkeypatch, "auto")
    pr = _wedged_red()
    orch = _build_orch(pr, has_driver=False)
    spawns: list[dict] = []
    _install_spawn_recorder(orch, spawns)
    _live(orch, pr)  # the live re-check sees the same wedged red

    assert await orch._pr_doctor_step("o/r", "feat/x", pr, rec=None) is True
    assert len(spawns) == 1
    assert spawns[0]["initial_prompt"] == build_pr_fix_prompt("o/r", pr)
    # Dedupe: the same head does not get a second session.
    assert await orch._pr_doctor_step("o/r", "feat/x", pr, rec=None) is False
    assert len(spawns) == 1


@pytest.mark.asyncio
async def test_definite_failure_is_actionable_with_the_running_siblings_named(monkeypatch, tmp_path):
    await _init_pr_doctor_db(tmp_path)
    pr = _wedged_red()
    orch = _build_orch(pr, has_driver=False)
    orch.pr_for = lambda repo, br: pr if br == "feat/x" else None  # type: ignore[method-assign]
    await _pr_pairs_stub(orch, [("o/r", "feat/x")])

    (item,) = await orch.automation_actionable("pr-doctor")
    assert item["id"] == TARGET
    assert item["actions"][0]["kind"] == "failing_ci"
    assert "integration-tests / test: integration (1/2)" in item["subtitle"]
    assert "still running" in item["subtitle"]


# --- 2. stuck checks: cancel and re-run, capped per head, then investigate ------


@pytest.mark.asyncio
async def test_stuck_checks_cancels_and_reruns_the_stuck_runs(monkeypatch, tmp_path):
    await _init_pr_doctor_db(tmp_path)
    await _set_mode(monkeypatch, "auto")
    pr = _stuck()
    orch = _build_orch(pr, has_driver=False)
    gh = _GitHub(_stuck_runs())
    _wire(orch, gh)

    assert await orch._pr_doctor_step("o/r", "feat/x", pr, rec=None) is True
    await _settle(orch)

    # Both stuck runs cancelled then re-run; the green run is untouched.
    assert gh.verbs() == ["cancel", "rerun", "cancel", "rerun"]
    posted = [a[-1] for a in gh.calls if a[:2] == ["-X", "POST"]]
    assert all("/103/" not in p for p in posted)
    st = await orch._pr_doctor_ctx.get_target_state(TARGET)
    assert st["stuck_reruns"]["head"] == "sha1" and st["stuck_reruns"]["count"] == 1
    # It does not spend the update-branch budget.
    assert st.get("total_mechanical", 0) == 0
    kinds = [e["kind"] for e in await orch._pr_doctor_ctx.list_events(target=TARGET)]
    assert "stuck_checks" in kinds and "stuck_rerun" in kinds and "stuck_rerun_done" in kinds


@pytest.mark.asyncio
async def test_stuck_rerun_force_cancels_when_a_plain_cancel_does_not_land(monkeypatch, tmp_path):
    await _init_pr_doctor_db(tmp_path)
    await _set_mode(monkeypatch, "auto")
    pr = _stuck()
    orch = _build_orch(pr, has_driver=False)
    gh = _GitHub(_stuck_runs()[:1], completes_after_polls=1)
    _wire(orch, gh)

    assert await orch._pr_doctor_step("o/r", "feat/x", pr, rec=None) is True
    await _settle(orch)
    assert gh.verbs() == ["cancel", "force-cancel", "rerun"]


@pytest.mark.asyncio
async def test_stuck_rerun_is_deduped_on_the_same_head(monkeypatch, tmp_path):
    """The next sweeps still see the old stuck snapshot: no second re-run inside
    the cooldown, and no repeat alert."""
    await _init_pr_doctor_db(tmp_path)
    await _set_mode(monkeypatch, "auto")
    pr = _stuck()
    orch = _build_orch(pr, has_driver=False)
    gh = _GitHub(_stuck_runs())
    _wire(orch, gh)

    assert await orch._pr_doctor_step("o/r", "feat/x", pr, rec=None) is True
    await _settle(orch)
    n_calls = len(gh.calls)
    for _ in range(3):
        assert await orch._pr_doctor_step("o/r", "feat/x", pr, rec=None) is False
    await _settle(orch)
    assert len(gh.calls) == n_calls
    events = await orch._pr_doctor_ctx.list_events(target=TARGET)
    assert sum(e["kind"] == "stuck_rerun" for e in events) == 1
    assert sum(e["kind"] == "stuck_checks" for e in events) == 1


@pytest.mark.asyncio
async def test_stuck_reruns_cap_per_head_then_spawn_an_investigation_once(monkeypatch, tmp_path):
    from server.sessions.pr_fix import build_stuck_checks_prompt
    await _init_pr_doctor_db(tmp_path)
    await _set_mode(monkeypatch, "auto")
    pr = _stuck()
    orch = _build_orch(pr, has_driver=False)
    gh = _GitHub(_stuck_runs())
    _wire(orch, gh)
    spawns: list[dict] = []
    _install_spawn_recorder(orch, spawns)
    _live(orch, pr)

    # Default cap: two re-runs at this head, each after the cooldown.
    assert await orch._pr_doctor_step("o/r", "feat/x", pr, rec=None) is True
    await _settle(orch)
    await _age_last_rerun(orch)
    assert await orch._pr_doctor_step("o/r", "feat/x", pr, rec=None) is True
    await _settle(orch)
    assert gh.verbs().count("rerun") == 4  # 2 runs x 2 re-runs
    assert spawns == []

    # Still stuck after the budget: hand the hang to a session, not a third re-run.
    await _age_last_rerun(orch)
    assert await orch._pr_doctor_step("o/r", "feat/x", pr, rec=None) is True
    await _settle(orch)
    assert gh.verbs().count("rerun") == 4
    assert len(spawns) == 1
    assert spawns[0]["initial_prompt"] == build_stuck_checks_prompt("o/r", pr)
    assert "never finishes" in spawns[0]["initial_prompt"]

    # Dedupe: the same head is not investigated (or re-run) again.
    assert await orch._pr_doctor_step("o/r", "feat/x", pr, rec=None) is False
    assert len(spawns) == 1 and gh.verbs().count("rerun") == 4


@pytest.mark.asyncio
async def test_a_push_starts_a_fresh_rerun_budget(monkeypatch, tmp_path):
    await _init_pr_doctor_db(tmp_path)
    await _set_mode(monkeypatch, "auto")
    pr = _stuck("sha1")
    orch = _build_orch(pr, has_driver=False)
    gh = _GitHub(_stuck_runs()[:1])
    _wire(orch, gh)

    assert await orch._pr_doctor_step("o/r", "feat/x", pr, rec=None) is True
    await _settle(orch)
    moved = _stuck("sha2")
    assert await orch._pr_doctor_step("o/r", "feat/x", moved, rec=None) is True
    await _settle(orch)
    st = await orch._pr_doctor_ctx.get_target_state(TARGET)
    assert st["stuck_reruns"]["head"] == "sha2" and st["stuck_reruns"]["count"] == 1


@pytest.mark.asyncio
async def test_stuck_rerun_failure_still_spends_the_budget(monkeypatch, tmp_path):
    """A refused re-run (e.g. a 403 without actions:write) is reported and counted,
    so the sweep cannot hammer GitHub — the cap still escalates to a session."""
    await _init_pr_doctor_db(tmp_path)
    await _set_mode(monkeypatch, "auto")
    pr = _stuck()
    orch = _build_orch(pr, has_driver=False)
    gh = _GitHub(_stuck_runs()[:1], rerun_rc=1)
    _wire(orch, gh)

    assert await orch._pr_doctor_step("o/r", "feat/x", pr, rec=None) is True
    await _settle(orch)
    st = await orch._pr_doctor_ctx.get_target_state(TARGET)
    assert st["stuck_reruns"]["count"] == 1
    failed = [e for e in await orch._pr_doctor_ctx.list_events(target=TARGET)
              if e["kind"] == "stuck_rerun_failed"]
    assert failed and failed[0]["detail"]["runs"] == {"101": "rerun_failed"}


@pytest.mark.asyncio
async def test_stuck_checks_propose_mode_takes_no_action(monkeypatch, tmp_path):
    await _init_pr_doctor_db(tmp_path)
    await _set_mode(monkeypatch, "propose")
    pr = _stuck()
    orch = _build_orch(pr, has_driver=False)
    gh = _GitHub(_stuck_runs())
    _wire(orch, gh)

    assert await orch._pr_doctor_step("o/r", "feat/x", pr, rec=None) is False
    await _settle(orch)
    assert gh.calls == []


@pytest.mark.asyncio
async def test_stuck_checks_are_actionable_and_manual_trigger_reruns(monkeypatch, tmp_path):
    await _init_pr_doctor_db(tmp_path)
    pr = _stuck()
    orch = _build_orch(pr, has_driver=False)
    orch.pr_for = lambda repo, br: pr if br == "feat/x" else None  # type: ignore[method-assign]
    await _pr_pairs_stub(orch, [("o/r", "feat/x")])
    gh = _GitHub(_stuck_runs()[:1])
    _wire(orch, gh)

    (item,) = await orch.automation_actionable("pr-doctor")
    assert item["id"] == TARGET
    assert item["actions"][0]["kind"] == "stuck_checks"
    assert "pr-affected-tests / test: affected unit+server" in item["subtitle"]

    result = await orch.automation_trigger("pr-doctor", TARGET, "stuck_checks")
    assert result["status"] == "rerun_started"
    await _settle(orch)
    assert gh.verbs() == ["cancel", "rerun"]
