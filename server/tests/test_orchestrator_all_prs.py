"""Tests for PipelinePr dataclass and SessionOrchestrator.all_prs()."""
from unittest import mock

import pytest

from server.github.pr_status import PipelinePr, PullRequestInfo
from server.sessions.orchestrator import SessionOrchestrator
from server.sessions.engine import AgentEngine
from server.sessions.types import SessionRecord


def _orch():
    return SessionOrchestrator(sdk_factory=mock.MagicMock(), poll_interval=9999.0,
                               usage_fn=lambda name: None)


def _make_record(orch, *, session_id, name, repo, authored_branches):
    rec = SessionRecord(
        id=session_id, name=name, account="a", engine=AgentEngine.CLAUDE_CODE, engine_session_id="", cols=80, rows=24,
        cwd="/tmp", repo=repo, authored_branches=authored_branches,
    )
    orch._records[session_id] = rec
    return rec


def test_pipeline_pr_round_trip_with_and_without_session():
    pr = PullRequestInfo(number=1, url="u", state="open", checks="none", title="t", repo="o/n")
    linked = PipelinePr(pr=pr, session_id="s1", session_name="Fix it")
    d = linked.to_dict()
    assert d["number"] == 1 and d["repo"] == "o/n"
    assert d["session"] == {"id": "s1", "name": "Fix it"}
    back = PipelinePr.from_dict(d)
    assert back.session_id == "s1" and back.session_name == "Fix it" and back.pr.repo == "o/n"

    unlinked = PipelinePr(pr=pr)
    assert unlinked.to_dict()["session"] is None
    assert PipelinePr.from_dict(unlinked.to_dict()).session_id is None


@pytest.mark.asyncio
async def test_all_prs_joins_population_to_sessions():
    """all_prs() attaches a session to population PRs that a session authored,
    and leaves unsessioned PRs with session_id=None. Stage order: parked first."""
    orch = _orch()
    # Population cache: repo o/n has PR #1 (parked) with a session, #2 (ready) without.
    orch._pr_population._cache["o/n"] = (
        PullRequestInfo(number=1, url="u1", state="open", checks="failing",
                        title="broken", repo="o/n", stage="parked"),
        PullRequestInfo(number=2, url="u2", state="open", checks="passing",
                        title="fine", repo="o/n", stage="ready"),
    )
    # A session that authored PR #1 (its session-branch poller knows it).
    orch._pr_poller._cache[("o/n", "feat/x")] = PullRequestInfo(
        number=1, url="u1", state="open", checks="failing", title="broken")
    _make_record(orch, session_id="s1", name="Fix it", repo="o/n",
                 authored_branches=["feat/x"])

    result = await orch.all_prs()
    by_num = {p.pr.number: p for p in result}
    assert by_num[1].session_id == "s1" and by_num[1].session_name == "Fix it"
    assert by_num[2].session_id is None
    # parked (urgency 0) sorts before ready
    assert [p.pr.number for p in result][0] == 1


@pytest.mark.asyncio
async def test_all_prs_links_a_live_automation_fix_session_by_origin_ref(isolated_db):
    """cairnea/KinDash#22707: PR Doctor's fix session ran on a worker and never
    authored the branch, so the PR read ``session: null`` while it was being fixed.
    The live automation session whose origin_ref names the PR is linked as
    ``fix_session``; an ended one, a human session and an issue ref are not."""
    from datetime import datetime
    from server.db import db_session
    from server.db.models import Session as DbSession

    orch = _orch()
    orch._pr_population._cache["o/n"] = (
        PullRequestInfo(number=1, url="u1", state="open", checks="failing",
                        title="broken", repo="o/n", stage="parked"),
        PullRequestInfo(number=2, url="u2", state="open", checks="failing",
                        title="also broken", repo="o/n", stage="parked"),
    )
    async with db_session() as db:
        db.add_all([
            DbSession(id="fix1", name="pr-doctor fix o/n#1", account_name="a", cwd="/tmp",
                      status="working", origin="pr-doctor", origin_ref="o/n#1",
                      created_at=datetime(2026, 12, 10, 17, 18)),
            DbSession(id="old", name="ended fix", account_name="a", cwd="/tmp",
                      status="ended", origin="pr-doctor", origin_ref="o/n#2"),
            DbSession(id="human", name="mine", account_name="a", cwd="/tmp",
                      status="working", origin=None, origin_ref="o/n#2"),
            DbSession(id="cons", name="consolidate", account_name="a", cwd="/tmp",
                      status="working", origin="pr-doctor", origin_ref="consolidate:o/n:1,2"),
        ])

    by_num = {p.pr.number: p for p in await orch.all_prs()}
    fix = by_num[1].fix_session
    assert fix is not None and (fix.id, fix.origin, fix.status) == ("fix1", "pr-doctor", "working")
    assert fix.started_at == "2026-12-10T17:18:00+00:00"
    assert by_num[1].session_id is None  # authorship is a separate link
    assert by_num[2].fix_session is None
    # Survives the daemon→edge RPC round trip.
    back = PipelinePr.from_dict(by_num[1].to_dict())
    assert back.fix_session == fix
