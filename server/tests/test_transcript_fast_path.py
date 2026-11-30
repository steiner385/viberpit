"""Transcript lookup must not scan every project dir.

A lookup that globs `<root>/projects/*/<csid>.jsonl` costs one stat per project
directory — ~2,000 on this deployment. When the account store is a remote (sshfs)
mount each stat is a network round-trip: a single lookup took >200s on rocky
(2026-08-21 outage), and 9-15s per call on an idle link on 2026-11-30, enough that a
restart's burst of resumes overran the 90s driver-start budget (#3575).

``transcript_repair.find_transcript`` is the ONE lookup (the orchestrator's
``_find_transcript`` and the driver's resume repair / flush wait both route through
it); these pin its cwd fast path and the driver's bound on it.
"""
from __future__ import annotations

import asyncio
import threading

import pytest

import server.sessions.transcript_repair as tr
from server.sessions.orchestrator import SessionOrchestrator as SO
from server.sessions.transcript_repair import find_transcript, project_dir_name


@pytest.fixture(autouse=True)
def _isolated_shared_base(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "shared_base", lambda: tmp_path / "shared")


def test_project_dir_name_matches_claude_encoding():
    """Verified against 12/12 real transcripts: '/', '.' and '_' all become '-'."""
    assert project_dir_name("/home/tony/GitHub/viberpit") == "-home-tony-GitHub-viberpit"
    assert (project_dir_name("/mnt/ssk-ssd/tony/GitHub/.viberpit/worktrees/KinDash/9f97")
            == "-mnt-ssk-ssd-tony-GitHub--viberpit-worktrees-KinDash-9f97")
    assert project_dir_name("/home/tony/my_repo") == "-home-tony-my-repo"


def test_fast_path_finds_without_globbing(tmp_path, monkeypatch):
    """With a cwd, the lookup stats one candidate and never lists projects/."""
    cfg = tmp_path / "cfg"
    cwd = "/home/tony/GitHub/ccswitch"
    proj = cfg / "projects" / project_dir_name(cwd)
    proj.mkdir(parents=True)
    (proj / "abc.jsonl").write_text("{}")
    for i in range(50):                      # many unrelated project dirs
        (cfg / "projects" / f"-other-{i}").mkdir()

    def _no_glob(*a, **k):
        raise AssertionError("glob must not run when the cwd fast path hits")
    monkeypatch.setattr(tr.glob, "glob", _no_glob)

    assert find_transcript(str(cfg), "abc", cwd) == str(proj / "abc.jsonl")


def test_fast_path_checks_the_shared_base_too(tmp_path, monkeypatch):
    """A rotted per-account projects symlink must not lose the transcript."""
    cwd = "/repo"
    proj = tmp_path / "shared" / "projects" / project_dir_name(cwd)
    proj.mkdir(parents=True)
    (proj / "s.jsonl").write_text("{}")
    monkeypatch.setattr(tr.glob, "glob", lambda *a, **k: pytest.fail("globbed"))

    assert find_transcript(str(tmp_path / "cfg"), "s", cwd) == str(proj / "s.jsonl")


def test_falls_back_to_glob_without_a_cwd(tmp_path):
    """No cwd (or an unexpected layout) must still resolve — correctness first."""
    cfg = tmp_path / "cfg"
    proj = cfg / "projects" / "-some-unrelated-encoding"
    proj.mkdir(parents=True)
    (proj / "xyz.jsonl").write_text("{}")

    assert find_transcript(str(cfg), "xyz", None) == str(proj / "xyz.jsonl")


def test_wrong_cwd_still_falls_back(tmp_path):
    """A stale cwd (e.g. after the repo root moved) must not lose the transcript."""
    cfg = tmp_path / "cfg"
    proj = cfg / "projects" / "-mnt-old-path"
    proj.mkdir(parents=True)
    (proj / "zzz.jsonl").write_text("{}")

    assert find_transcript(str(cfg), "zzz", "/home/tony/new/path") == str(proj / "zzz.jsonl")


def test_orchestrator_lookup_is_the_shared_one(tmp_path):
    """The orchestrator's lookup must not drift from the driver's again (#3575)."""
    cfg = tmp_path / "cfg"
    cwd = "/r"
    proj = cfg / "projects" / project_dir_name(cwd)
    proj.mkdir(parents=True)
    (proj / "o.jsonl").write_text("{}")
    o = SO.__new__(SO)
    assert o._find_transcript(str(cfg), "o", cwd) == str(proj / "o.jsonl")


# ── the driver's resume repair never eats the driver-start budget ────────────

def _driver(cd, **kw):
    from server.sessions.permissions import PermissionRegistry
    from server.tests.fakes.fake_sdk import FakeSDKClient

    def _factory(cwd, config_dir, can_use_tool, mode, resume, **_):
        return FakeSDKClient([], on_can_use_tool=can_use_tool)
    return cd.ClaudeAgentDriver("s", "a", "/home/me/repo", "/tmp/cfg", mode="interactive",
                                sdk_factory=_factory, registry=PermissionRegistry(),
                                identity="me", resume="cs-1", **kw)


def test_driver_start_passes_its_cwd_to_the_lookup(monkeypatch):
    import server.sessions.claude_driver as cd

    seen: list[tuple] = []
    monkeypatch.setattr(cd, "find_transcript",
                        lambda cfg, sid, cwd=None: seen.append((cfg, sid, cwd)) or None)

    async def run():
        d = _driver(cd)
        await d.start()
        await d.aclose()
    asyncio.run(run())
    assert seen == [("/tmp/cfg", "cs-1", "/home/me/repo")]


def test_driver_start_proceeds_when_the_lookup_overruns(monkeypatch):
    """A wedged lookup is abandoned at its budget and the repair is skipped — start
    still spawns the CLI instead of blowing the 90s driver-start budget."""
    import server.sessions.claude_driver as cd

    release = threading.Event()
    repaired: list[str] = []

    def _slow_find(cfg, sid, cwd=None):
        release.wait(5)
        return "/tmp/cfg/projects/x/cs-1.jsonl"
    monkeypatch.setattr(cd, "find_transcript", _slow_find)
    monkeypatch.setattr(cd, "repair_transcript",
                        lambda path, **kw: repaired.append(path) or 0)
    monkeypatch.setattr(cd, "_RESUME_REPAIR_BUDGET_S", 0.05)

    async def run():
        d = _driver(cd)
        try:
            await asyncio.wait_for(d.start(), timeout=3)
            assert d._client is not None
        finally:
            release.set()
            await d.aclose()
    asyncio.run(run())
    assert repaired == []      # a late answer is dropped, never acted on
