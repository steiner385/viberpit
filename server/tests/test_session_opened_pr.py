"""The draft-PR guard's ownership check: a session opened a PR when its own transcript
holds the successful ``gh pr create`` for it, or the PR's head is the session's own
worktree branch — never for a PR Doctor session spawned onto someone else's PR."""
import pytest

from server.sessions.events import ToolCall, ToolKind, ToolResult
from server.sessions.replay import ReplayWindow


def _orch(*, origin=None, branch="vp/abc123", repo="o/r", windows=None):
    import server.sessions.orchestrator as orch_mod
    from server.sessions.engine import AgentEngine
    from server.sessions.types import SessionRecord
    orch = orch_mod.SessionOrchestrator.__new__(orch_mod.SessionOrchestrator)
    orch._records = {"s1": SessionRecord(
        id="s1", name="n", account="a", engine=AgentEngine.CLAUDE_CODE,
        engine_session_id="", cols=80, rows=24, cwd="/tmp", status="in_progress",
        repo=repo, branch=branch, origin=origin)}
    calls: list = []

    async def transcript_window(sid, **kw):
        calls.append(kw.get("limit"))
        return windows.pop(0) if windows else None
    orch.transcript_window = transcript_window
    orch.calls = calls
    return orch


def _created(url, total=3):
    return ReplayWindow(events=[
        ToolCall("t", "c", "Bash", ToolKind.BASH, {"command": "gh pr create --draft"}),
        ToolResult("c", True, {"content": url})], earliest_turn=0, total_turns=total)


@pytest.mark.asyncio
async def test_a_pr_the_session_created_is_its_own_in_any_repo():
    orch = _orch(windows=[_created("https://github.com/Other/Repo/pull/7")])
    assert await orch._session_opened_pr("s1", "other/repo", 7, "feat/elsewhere")


@pytest.mark.asyncio
async def test_a_dispatched_pr_doctor_session_does_not_own_the_pr_it_fixes():
    orch = _orch(origin="pr-doctor", branch="feat/spec",
                 windows=[ReplayWindow(events=[], earliest_turn=0, total_turns=1)])
    assert not await orch._session_opened_pr("s1", "o/r", 17, "feat/spec")


@pytest.mark.asyncio
async def test_head_on_the_sessions_own_branch_is_its_own():
    orch = _orch(windows=[])  # replay unavailable: the branch still answers
    assert await orch._session_opened_pr("s1", "O/R", 17, "vp/abc123")


@pytest.mark.asyncio
@pytest.mark.parametrize("repo, head, branch", [
    ("o/r", "feat/someone-else", "vp/abc123"),
    ("x/y", "vp/abc123", "vp/abc123"),      # same branch name, other repo
    ("o/r", "main", "main"),                # a session sitting on the default branch
])
async def test_other_prs_are_not_its_own(repo, head, branch):
    orch = _orch(branch=branch, windows=[_created("https://github.com/o/r/pull/9")])
    assert not await orch._session_opened_pr("s1", repo, 17, head)


@pytest.mark.asyncio
async def test_creates_are_read_incrementally_and_a_failed_replay_is_retried():
    orch = _orch(branch=None, windows=[
        None,                                                 # first replay fails
        ReplayWindow(events=[], earliest_turn=0, total_turns=4),   # full baseline
        ReplayWindow(events=[], earliest_turn=3, total_turns=6),   # tail probe
        _created("https://github.com/o/r/pull/17", total=6),       # the new suffix
    ])
    assert not await orch._session_opened_pr("s1", "o/r", 17, "x")
    assert not await orch._session_opened_pr("s1", "o/r", 17, "x")
    assert await orch._session_opened_pr("s1", "o/r", 17, "x")
    assert orch.calls == [None, None, 1, 3]


@pytest.mark.asyncio
async def test_unknown_session_owns_nothing():
    orch = _orch()
    assert not await orch._session_opened_pr("nope", "o/r", 1, "vp/abc123")


def test_session_factory_binds_owns_pr_only_for_a_factory_that_declares_it():
    orch = _orch()
    orch._overlays = {}
    orch._display_env = lambda sid: {}
    orch._oat_env = lambda sid: {}
    seen = {}

    def real_like(cwd, cfg, cut, mode, resume, *, on_pre_compact=None, owns_pr=None):
        seen["owns_pr"] = owns_pr

    def fake(cwd, cfg, cut, mode, resume, *, on_pre_compact=None):
        seen["fake"] = True

    orch._sdk_factory = real_like
    orch._session_factory("s1")("/tmp", "/cfg", None, "default", None)
    assert seen["owns_pr"].func == orch._session_opened_pr
    assert seen["owns_pr"].args == ("s1",)
    def with_grants(cwd, cfg, cut, mode, resume, *, on_pre_compact=None, owns_pr=None,
                    ready_grants=None):
        seen["ready_grants"] = ready_grants

    orch._sdk_factory = with_grants
    orch._session_factory("s1")("/tmp", "/cfg", None, "default", None)
    assert seen["ready_grants"].session_id == "s1"
    orch._sdk_factory = fake
    orch._session_factory("s1")("/tmp", "/cfg", None, "default", None)
    assert seen["fake"]


# ── #3650: a create the strict parser cannot attribute (piped, compound) ─────────────
# The strict replay parser credits only a terminal, unpiped `gh pr create`. A session
# that ran `git push && gh pr create … 2>&1 | grep ^https` was refused `gh pr ready` on
# its OWN draft. Such a create is corroborated by GitHub instead: the PR's createdAt
# falls inside the tool call's own window (an "already exists" URL never does).

PIPED = ('git commit -m x && git push -u origin b && gh pr create --draft --title t '
         '--body b 2>&1 | grep -E "^https"')
CREATE_T0, CREATE_T1 = 1_000_000_000_000.0, 1_000_000_004_000.0


def _piped(url, *, command=PIPED, ok=True, total=3):
    return ReplayWindow(events=[
        ToolCall("t", "c", "Bash", ToolKind.BASH, {"command": command}, ts=CREATE_T0),
        ToolResult("c", ok, {"content": url}, ts=CREATE_T1)],
        earliest_turn=0, total_turns=total)


def _created_at(monkeypatch, value):
    monkeypatch.setattr("server.github.pr_poller.pr_created_at",
                        lambda repo, number: value)


@pytest.mark.asyncio
async def test_a_piped_compound_create_is_owned_when_github_dates_the_pr_inside_the_call(
        monkeypatch):
    _created_at(monkeypatch, CREATE_T0 + 2_000)
    orch = _orch(branch=None, windows=[_piped("https://github.com/o/r/pull/30")])
    assert await orch._session_opened_pr("s1", "o/r", 30, "cairnea/tend")


@pytest.mark.asyncio
@pytest.mark.parametrize("created_at", [
    CREATE_T0 - 3_600_000,   # an existing PR whose URL `gh pr create` echoed ("already exists")
    CREATE_T1 + 3_600_000,
    None,                    # GitHub unreadable: no evidence
])
async def test_a_piped_create_naming_a_pr_not_created_in_the_call_is_not_owned(
        monkeypatch, created_at):
    _created_at(monkeypatch, created_at)
    orch = _orch(branch=None, windows=[_piped("https://github.com/o/r/pull/30")])
    assert not await orch._session_opened_pr("s1", "o/r", 30, "someone/else")


@pytest.mark.asyncio
@pytest.mark.parametrize("command, ok", [
    ("gh pr view 30 | grep ^https", True),                 # not a create at all
    ('echo "gh pr create" && gh pr list --json url', True),  # prose, no create
    (PIPED, False),                                        # failed tool result
])
async def test_only_a_successful_create_command_is_an_attempt(monkeypatch, command, ok):
    _created_at(monkeypatch, CREATE_T0 + 1_000)
    orch = _orch(branch=None, windows=[_piped("https://github.com/o/r/pull/30",
                                              command=command, ok=ok)])
    assert not await orch._session_opened_pr("s1", "o/r", 30, "someone/else")
