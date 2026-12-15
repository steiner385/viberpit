"""#3733: the Pipeline ``main`` lane reads every watched repo's default-branch tip,
not only the deploy controller's own checkout. On 2026-12-10 the header said "All
systems green" while cairnea/KinDash ``main`` had open ``main-red`` issues — the
controller (steiner385/viberpit) was the lane's only source."""
import asyncio
import json
from types import SimpleNamespace

import server.github.pr_population as pop
from server.github.main_tip import MainTip, build_main_tip_query, parse_main_tip_response
from server.github.pr_population import PrPopulationPoller, _default_main_tip_query
from server.pipeline.lane_health import merge_lane_health, tip_lane_health


def _node(sha="abc1234567", state="SUCCESS", issues=(), branch="main"):
    return {"defaultBranchRef": {"name": branch, "target": {
        "oid": sha, "statusCheckRollup": {"state": state} if state else None}},
        "issues": {"nodes": [{"number": n} for n in issues]}}


# --- query + parse ---------------------------------------------------------------

def test_query_aliases_each_repo_and_reads_the_main_red_labels():
    q = build_main_tip_query(["cairnea/KinDash", "steiner385/viberpit"])
    assert 'r0: repository(owner: "cairnea", name: "KinDash")' in q
    assert 'r1: repository(owner: "steiner385", name: "viberpit")' in q
    assert "defaultBranchRef" in q and "statusCheckRollup" in q
    assert '["main-red", "ci-main-red"]' in q and "states: OPEN" in q
    assert build_main_tip_query([]) == ""


def test_parse_reads_tip_rollup_and_open_main_red_issues():
    repos = ["a/x", "a/y", "a/gone", "a/empty"]
    resp = {"data": {"r0": _node(state="FAILURE", issues=(22700, 22650)),
                     "r1": _node(state=None), "r2": None,
                     "r3": {"defaultBranchRef": None, "issues": {"nodes": []}}}}
    out = parse_main_tip_response(resp, repos)
    assert out == {
        "a/x": MainTip(branch="main", sha="abc1234567", rollup="FAILURE", red_issues=(22700, 22650)),
        "a/y": MainTip(branch="main", sha="abc1234567", rollup=None),
    }


def test_an_escalated_main_red_issue_is_read_off_its_label():
    assert "labels(first: 20)" in build_main_tip_query(["a/x"])
    node = _node(state="FAILURE")
    node["issues"] = {"nodes": [{"number": 5, "labels": {"nodes": [{"name": "ci-main-red"},
                                                                   {"name": "ci-escalated"}]}}]}
    tip = parse_main_tip_response({"data": {"r0": node, "r1": _node(issues=(6,))}},
                                  ["a/x", "a/y"])
    assert tip["a/x"].escalated and not tip["a/y"].escalated
    assert tip_lane_health(tip["a/x"])["mainRedEscalated"] is True
    assert "mainRedEscalated" not in tip_lane_health(tip["a/y"])


# --- lane mapping ----------------------------------------------------------------

def test_tip_lane_health_maps_rollup_to_the_controller_vocabulary():
    tip = lambda state: MainTip(branch="main", sha="s1", rollup=state)  # noqa: E731
    assert tip_lane_health(tip("SUCCESS")) == {"main": "green", "tipSha": "s1", "tipCi": "green"}
    assert tip_lane_health(tip("FAILURE")) == {"main": "red", "tipSha": "s1", "tipCi": "red"}
    assert tip_lane_health(tip("ERROR"))["main"] == "red"
    assert tip_lane_health(tip("PENDING")) == {"main": "amber", "tipSha": "s1", "tipCi": "pending"}
    assert tip_lane_health(tip("EXPECTED"))["main"] == "amber"
    # An unknown rollup state is unreadable: blind, never a false green.
    assert tip_lane_health(tip("WHAT"))["main"] == "blind"


def test_an_open_main_red_issue_holds_the_lane_red_over_a_green_tip():
    out = tip_lane_health(MainTip(branch="main", sha="s1", rollup="SUCCESS", red_issues=(22700,)))
    assert out == {"main": "red", "tipSha": "s1", "tipCi": "green", "mainRedIssue": 22700}
    # Even a repo with no tip CI at all is red while the issue is open.
    assert tip_lane_health(MainTip(branch="main", sha="s1", rollup=None, red_issues=(7,)))["main"] == "red"


def test_a_tip_with_no_checks_makes_no_claim_and_a_stale_reading_is_blind():
    assert tip_lane_health(MainTip(branch="main", sha="s1", rollup=None)) is None
    assert tip_lane_health(None) == {"main": "blind", "tipSha": None, "tipCi": "unavailable"}


def test_the_controller_verdict_wins_for_its_own_repo_case_insensitively():
    tips = {"Steiner385/ViberPit": {"main": "red", "tipSha": "gh", "tipCi": "red"},
            "cairnea/KinDash": {"main": "red", "tipSha": "k", "tipCi": "red"}}
    controller = {"steiner385/viberpit": {"main": "amber", "tipSha": "c", "tipCi": "pending"}}
    assert merge_lane_health(tips, controller) == {
        "steiner385/viberpit": {"main": "amber", "tipSha": "c", "tipCi": "pending"},
        "cairnea/KinDash": {"main": "red", "tipSha": "k", "tipCi": "red"},
    }
    assert merge_lane_health(tips, {}) == tips


# --- the gh read -----------------------------------------------------------------

def test_default_query_runs_once_per_owner_with_that_owners_token(monkeypatch):
    calls = []

    def fake_run_gh(args, token=None):
        calls.append(token)
        body = {"data": {"r0": _node(sha=f"sha-{token}")}}
        return SimpleNamespace(returncode=0, stdout=json.dumps(body), stderr="")

    monkeypatch.setattr(pop.app_auth, "token_for_owner", lambda owner: f"tok-{owner}")
    monkeypatch.setattr(pop.gitrepos, "_run_gh", fake_run_gh)
    out = _default_main_tip_query(["acme/web", "cairnea/KinDash"])
    assert sorted(calls) == ["tok-acme", "tok-cairnea"]
    assert out["cairnea/KinDash"].sha == "sha-tok-cairnea"
    assert out["acme/web"].sha == "sha-tok-acme"


def test_default_query_keeps_live_repos_when_one_is_deleted(monkeypatch):
    def fake_run_gh(args, token=None):
        body = {"data": {"r0": None, "r1": _node()},
                "errors": [{"type": "NOT_FOUND", "path": ["r0"], "message": "Could not resolve"}]}
        return SimpleNamespace(returncode=1, stdout=json.dumps(body),
                               stderr="gh: Could not resolve to a Repository")

    monkeypatch.setattr(pop.app_auth, "token_for_owner", lambda owner: None)
    monkeypatch.setattr(pop.gitrepos, "_run_gh", fake_run_gh)
    assert list(_default_main_tip_query(["o/gone", "o/live"])) == ["o/live"]


# --- the poller ------------------------------------------------------------------

def _poller(tip_fn, clock):
    return PrPopulationPoller(
        query_fn=lambda repo: {"data": {"repository": {"pullRequests": {"nodes": []}}}},
        main_tip_query_fn=tip_fn, main_tip_stale_s=300.0, clock=clock)


def test_poller_serves_tips_and_ages_a_failing_read_into_unreadable():
    now = [1000.0]
    fail = [False]
    tip = MainTip(branch="main", sha="s", rollup="SUCCESS")

    def tip_fn(repos):
        if fail[0]:
            raise RuntimeError("boom")
        return {r: tip for r in repos}

    p = _poller(tip_fn, lambda: now[0])
    asyncio.run(p.refresh_once(["cairnea/KinDash"]))
    assert p.main_tips() == {"cairnea/KinDash": tip}
    # A failed read keeps the last reading while it is fresh...
    fail[0] = True
    now[0] += 100
    asyncio.run(p.refresh_once(["cairnea/KinDash"]))
    assert p.main_tips() == {"cairnea/KinDash": tip}
    # ...and serves it as unreadable once stale: never a last-known green.
    now[0] += 300
    assert p.main_tips() == {"cairnea/KinDash": None}


def test_poller_drops_repos_no_longer_watched_or_resolved():
    tip = MainTip(branch="main", sha="s", rollup="FAILURE")
    resolved = [{"o/a": tip, "o/b": tip}]
    p = _poller(lambda repos: resolved[0], lambda: 0.0)
    asyncio.run(p.refresh_once(["o/a", "o/b"]))
    assert set(p.main_tips()) == {"o/a", "o/b"}
    resolved[0] = {"o/a": tip}  # o/b deleted on GitHub: no claim, not "blind" forever
    asyncio.run(p.refresh_once(["o/a", "o/b"]))
    assert set(p.main_tips()) == {"o/a"}
    asyncio.run(p.refresh_once(["o/c"]))  # o/a unwatched
    assert "o/a" not in p.main_tips()


# --- the frame -------------------------------------------------------------------

def test_build_state_main_tip_ctx_is_best_effort():
    from server.api.pipeline import _main_tip_ctx

    class NoRead:
        pass

    class Boom:
        async def main_tip_lane_health(self):
            raise RuntimeError("daemon blip")

    class Ok:
        async def main_tip_lane_health(self):
            return {"cairnea/KinDash": {"main": "red"}}

    async def run():
        assert await _main_tip_ctx(NoRead()) == {}
        assert await _main_tip_ctx(Boom()) == {}
        assert await _main_tip_ctx(Ok()) == {"cairnea/KinDash": {"main": "red"}}

    asyncio.run(run())


def test_orchestrator_main_tip_lane_health_omits_repos_without_a_claim():
    from server.sessions.orchestrator import SessionOrchestrator

    class Pop:
        def main_tips(self):
            return {"o/red": MainTip(branch="main", sha="s", rollup="FAILURE"),
                    "o/noci": MainTip(branch="main", sha="s", rollup=None),
                    "o/stale": None}

    orch = SimpleNamespace(_pr_population=Pop())
    out = asyncio.run(SessionOrchestrator.main_tip_lane_health(orch))  # type: ignore[arg-type]
    assert out == {"o/red": {"main": "red", "tipSha": "s", "tipCi": "red"},
                   "o/stale": {"main": "blind", "tipSha": None, "tipCi": "unavailable"}}
