import asyncio
import logging
import subprocess

import pytest

import server.github.pr_population as pop
from server.github.pr_population import PrPopulationPoller


def _resp(number: int, state: str = "OPEN"):
    return {"data": {"repo": {
        "deployments": {"nodes": []},
        "pullRequests": {"nodes": [{
            "number": number, "url": f"u{number}", "title": "t", "state": state,
            "isDraft": False, "updatedAt": "2026-06-25T00:00:00Z", "mergedAt": None,
            "headRefOid": "x", "mergeStateStatus": "CLEAN",
            "commits": {"nodes": [{"commit": {"statusCheckRollup":
                {"state": "SUCCESS", "contexts": {"nodes": []}}}}]},
        }]},
    }, "merged": {"nodes": []}}}


def test_refresh_once_caches_per_repo():
    calls = []

    def qfn(repo: str) -> dict:
        calls.append(repo)
        return _resp(1 if repo == "o/a" else 2)

    p = PrPopulationPoller(query_fn=qfn)
    p.set_repos_provider(lambda: ["o/a", "o/b"])
    asyncio.run(p.refresh_once(["o/a", "o/b"]))

    assert sorted(calls) == ["o/a", "o/b"]
    assert [pr.number for pr in p.cached("o/a")] == [1]
    assert [pr.number for pr in p.cached("o/b")] == [2]
    assert p.cached("o/a")[0].repo == "o/a"


def test_one_failing_repo_does_not_blank_others():
    def qfn(repo: str) -> dict:
        if repo == "o/bad":
            raise RuntimeError("gh exploded")
        return _resp(5)

    p = PrPopulationPoller(query_fn=qfn)
    asyncio.run(p.refresh_once(["o/good", "o/bad"]))

    assert [pr.number for pr in p.cached("o/good")] == [5]
    assert p.cached("o/bad") == ()  # failed repo simply has no entry; good one survives


def test_cached_unknown_repo_is_empty_tuple():
    p = PrPopulationPoller(query_fn=lambda r: _resp(1))
    assert p.cached("never/seen") == ()


def test_failed_repo_records_reason_and_success_clears_it():
    """A repo whose fetch fails (e.g. GitHub 504) has no cache entry to fall back on,
    so without this it just vanished from all()/cached() with only a WARNING line —
    cairnea/KinDash sat invisible on the pipeline board for exactly that reason."""
    failing = {"o/bad"}

    def qfn(repo: str) -> dict:
        if repo in failing:
            raise RuntimeError("gh: HTTP 504")
        return _resp(5)

    p = PrPopulationPoller(query_fn=qfn)
    asyncio.run(p.refresh_once(["o/good", "o/bad"]))

    assert p.last_error("o/bad") == "gh: HTTP 504"
    assert p.errors() == {"o/bad": "gh: HTTP 504"}
    assert p.last_error("o/good") is None
    assert p.cached("o/bad") == ()  # still no entry — the reason is what's new

    failing.clear()  # GitHub recovers
    asyncio.run(p.refresh_once(["o/good", "o/bad"]))
    assert p.last_error("o/bad") is None
    assert p.errors() == {}
    assert [pr.number for pr in p.cached("o/bad")] == [5]


def test_error_entry_dropped_when_repo_no_longer_watched():
    def qfn(repo: str) -> dict:
        raise RuntimeError("boom")

    p = PrPopulationPoller(query_fn=qfn)
    asyncio.run(p.refresh_once(["o/gone"]))
    assert "o/gone" in p.errors()
    asyncio.run(p.refresh_once(["o/other"]))
    assert "o/gone" not in p.errors()


def test_cache_entry_dropped_when_repo_no_longer_watched():
    """#3731 sibling: a repo that leaves the watch list must not keep serving its
    last PR list from ``all()``/``cached()``. PR Doctor sweeps ``all()``, so a
    frozen repo kept being judged (and acted on) from a snapshot nothing refreshed."""
    p = PrPopulationPoller(query_fn=lambda r: _resp(5))
    asyncio.run(p.refresh_once(["o/gone", "o/other"]))
    assert [pr.number for pr in p.cached("o/gone")] == [5]

    asyncio.run(p.refresh_once(["o/other"]))
    assert p.cached("o/gone") == ()
    assert set(p.all()) == {"o/other"}


def test_last_error_unknown_or_empty_repo_is_none():
    p = PrPopulationPoller(query_fn=lambda r: _resp(1))
    assert p.last_error("never/seen") is None
    assert p.last_error(None) is None


def test_github_5xx_logs_info_not_a_warning(caplog):
    """A GitHub-side 5xx is the poller's own outage to wait out, not a defect to
    chase (#1839's read). This loop retries every tick, so filing it at WARNING
    the old way re-mints the same non-actionable auto-error issue on a schedule
    — #1681 was 600+ occurrences of exactly that in a day."""
    def qfn(repo: str) -> dict:
        raise pop.gitrepos.GhError("gh: HTTP 502")

    p = PrPopulationPoller(query_fn=qfn)
    with caplog.at_level(logging.DEBUG):
        asyncio.run(p.refresh_once(["o/bad"]))

    assert p.cached("o/bad") == ()
    warned = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warned == [], f"a 5xx must not warn: {[r.getMessage() for r in warned]}"
    info = [r for r in caplog.records if r.levelno == logging.INFO]
    assert any("pr_population.refresh_unavailable" in r.getMessage() for r in info)


def test_graphql_internal_error_logs_info_not_a_warning(caplog):
    """#3025: GitHub's generic GraphQL internal-error envelope is the same
    transient as a 5xx; its per-occurrence request id must not file issues."""
    def qfn(repo: str) -> dict:
        raise pop.gitrepos.GhError(
            "gh: Something went wrong while executing your query on "
            "2026-10-12T12:52:08Z. Please include `8A50:3B861C:7E1F7:1A4AE1:6ACCD7F6`"
            " when reporting this issue.")

    p = PrPopulationPoller(query_fn=qfn)
    with caplog.at_level(logging.DEBUG):
        asyncio.run(p.refresh_once(["o/bad"]))

    warned = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warned == [], [r.getMessage() for r in warned]
    assert any("pr_population.refresh_unavailable" in r.getMessage()
               for r in caplog.records if r.levelno == logging.INFO)


def test_non_5xx_failure_still_warns(caplog):
    """The demotion is specific to a GitHub 5xx — any other target-specific
    failure keeps reporting at WARNING with repo= exactly as before."""
    def qfn(repo: str) -> dict:
        raise pop.gitrepos.GhError("gh: not found (HTTP 404)")

    p = PrPopulationPoller(query_fn=qfn)
    with caplog.at_level(logging.DEBUG):
        asyncio.run(p.refresh_once(["o/bad"]))

    assert p.cached("o/bad") == ()
    warned = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warned) == 1
    assert "pr_population.refresh_failed repo=o/bad" in warned[0].getMessage()


@pytest.mark.parametrize("stderr", [
    "unexpected end of JSON input",                            # #2490
    "stream error: stream ID 1; CANCEL; received from peer",   # #2677
])
def test_fetch_merged_edge_cutoff_logs_info_not_a_warning(caplog, monkeypatch, stderr):
    """#2490/#2677: GitHub's edge can cut the merged-half response short —
    surfacing as gh's Go JSON decoder hitting "unexpected end of JSON input", or
    its HTTP/2 client reporting a peer stream reset — rather than a
    ``gh: ... (HTTP 5xx)``-style message. The same self-healing edge condition
    as a bare 5xx (#1839's read), just a different gh error string. This loop
    retries every poll, so it must not also file an auto-error."""
    def fake_run_gh(args, **kwargs):
        return subprocess.CompletedProcess(args, 1, "", stderr)

    monkeypatch.setattr(pop.gitrepos, "_run_gh", fake_run_gh)

    with caplog.at_level(logging.DEBUG):
        merged = pop._fetch_merged("o/bad", 14, token=None)

    assert merged is None
    warned = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warned == [], f"a truncated response must not warn: {[r.getMessage() for r in warned]}"
    info = [r for r in caplog.records if r.levelno == logging.INFO]
    assert any("pr_population.merged_fetch_unavailable" in r.getMessage() for r in info)


def test_fetch_merged_non_transient_failure_still_warns(caplog, monkeypatch):
    """The demotion is specific to a transient GitHub-edge failure — any other
    target-specific failure keeps reporting at WARNING with repo= as before."""
    def fake_run_gh(args, **kwargs):
        return subprocess.CompletedProcess(args, 1, "", "gh: not found (HTTP 404)")

    monkeypatch.setattr(pop.gitrepos, "_run_gh", fake_run_gh)

    with caplog.at_level(logging.DEBUG):
        merged = pop._fetch_merged("o/bad", 14, token=None)

    assert merged is None
    warned = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warned) == 1
    assert "pr_population.merged_fetch_failed repo=o/bad" in warned[0].getMessage()


@pytest.mark.parametrize("exc,level", [
    (ConnectionRefusedError(111, "Connection refused"), logging.INFO),
    (ValueError("bad sql"), logging.WARNING),
])
def test_timeline_capture_db_failure_log_level(monkeypatch, caplog, exc, level):
    """A DB connectivity blip is INFO (no auto-error); a real defect stays WARNING (#2792)."""
    async def boom(*_a, **_k):
        raise exc

    p = PrPopulationPoller(query_fn=lambda repo: _resp(1))
    monkeypatch.setattr(p, "_capture_timeline", boom)
    with caplog.at_level(logging.INFO, logger=pop.log.name):
        asyncio.run(p.refresh_once(["o/a"]))

    recs = [r for r in caplog.records if "pr_population.timeline_capture_failed" in r.getMessage()]
    assert [r.levelno for r in recs] == [level]


def _env_supplement_response():
    return {"data": {"repo": {
        "deployments": {"nodes": []},
        "environments": {"nodes": [{"name": "admin-production"}]},
    }}}


@pytest.mark.parametrize("stderr,warns", [
    ("gh: HTTP 502", False),                  # #3155: GitHub edge, retried next tick
    ("gh: not found (HTTP 404)", True),
])
def test_env_supplement_edge_failure_demotes_to_info(caplog, monkeypatch, stderr, warns):
    def fake_run_gh(args, **kwargs):
        return subprocess.CompletedProcess(args, 1, "", stderr)

    monkeypatch.setattr(pop.gitrepos, "_run_gh", fake_run_gh)

    with caplog.at_level(logging.DEBUG):
        pop._supplement_env_deployments(_env_supplement_response(), "o/r", None)

    warned = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert bool(warned) is warns
    assert any(
        "pr_population.env_supplement_failed" in r.getMessage() for r in caplog.records
    )


_REPO_GONE = ("gh: Could not resolve to a Repository with the name 'o/gone'.\n"
              "Could not resolve to a Repository with the name 'o/gone'.")


def test_deleted_repo_logs_info_once_not_a_warning(caplog):
    """#3413: a repo deleted on GitHub stays watched forever (an archived
    session still names it), so every tick hit WARNING and re-filed an
    auto-error. Repo-gone is permanent and not ours to fix: INFO on the first
    tick, DEBUG thereafter, and the board keeps the reason in last_error."""
    def qfn(repo: str) -> dict:
        raise pop.gitrepos.GhError(_REPO_GONE)

    p = PrPopulationPoller(query_fn=qfn)
    with caplog.at_level(logging.DEBUG):
        asyncio.run(p.refresh_once(["o/gone"]))
        asyncio.run(p.refresh_once(["o/gone"]))

    warned = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warned == [], [r.getMessage() for r in warned]
    info = [r for r in caplog.records if r.levelno == logging.INFO
            and "pr_population.repo_not_found repo=o/gone" in r.getMessage()]
    assert len(info) == 1
    assert "Could not resolve to a Repository" in p.last_error("o/gone")


def test_deleted_repo_relogs_after_it_comes_back(caplog):
    """A recovered repo (recreated / transfer restored) clears the once-latch,
    so a later disappearance is reported again."""
    gone = {"o/gone": True}

    def qfn(repo: str) -> dict:
        if gone[repo]:
            raise pop.gitrepos.GhError(_REPO_GONE)
        return {"data": {"repo": {"open": {"nodes": []}, "merged": {"nodes": []}}}}

    p = PrPopulationPoller(query_fn=qfn)
    with caplog.at_level(logging.DEBUG):
        asyncio.run(p.refresh_once(["o/gone"]))
        gone["o/gone"] = False
        asyncio.run(p.refresh_once(["o/gone"]))
        gone["o/gone"] = True
        asyncio.run(p.refresh_once(["o/gone"]))

    info = [r for r in caplog.records if r.levelno == logging.INFO
            and "pr_population.repo_not_found" in r.getMessage()]
    assert len(info) == 2


# --- Merged PRs stay tracked until every deploy category has them -----------
# cairnea/KinDash, 2026-12-15: the merged half came back empty (a host gh
# condition, logged only at DEBUG) and every merged PR left the board — the
# Deploying tile read 0 while 38 PRs waited on `kindash / production`.

from datetime import datetime, timezone  # noqa: E402

_NOW = datetime(2026, 12, 15, 17, 0, tzinfo=timezone.utc)


def _merged_node(number: int, merged_at: str) -> dict:
    return {"number": number, "url": f"u{number}", "title": "t", "state": "MERGED",
            "isDraft": False, "updatedAt": merged_at, "mergedAt": merged_at,
            "headRefOid": "x", "mergeCommit": {"oid": f"m{number}"}}


def _prod_dep(cutoff: str) -> dict:
    return {"latestEnvironment": "kindash / production", "commitOid": "c",
            "latestStatus": {"state": "SUCCESS"}, "commit": {"committedDate": cutoff}}


def _merged_resp(nodes, *, prod_cutoff="2026-12-15T02:00:00Z", complete=True):
    merged = None if nodes is None else {"nodes": nodes, "complete": complete}
    return {"data": {"repo": {"deployments": {"nodes": [_prod_dep(prod_cutoff)]},
                              "pullRequests": {"nodes": []}},
                     "merged": merged}}


def _numbers(p, repo="o/r"):
    return sorted(pr.number for pr in p.cached(repo))


def test_failed_merged_half_keeps_last_merged_prs():
    """The incident: a merged-half miss must not blank the Merged/Deploying lanes."""
    live = [_merged_node(1, "2026-12-15T01:00:00Z"),   # on prod
            _merged_node(2, "2026-12-15T10:00:00Z")]   # awaiting prod
    responses = [_merged_resp(live), _merged_resp(None)]
    p = PrPopulationPoller(query_fn=lambda r: responses.pop(0), now_fn=lambda: _NOW)

    asyncio.run(p.refresh_once(["o/r"]))
    assert _numbers(p) == [1, 2]
    asyncio.run(p.refresh_once(["o/r"]))  # merged search failed this cycle
    assert _numbers(p) == [1, 2]
    by_num = {pr.number: pr for pr in p.cached("o/r")}
    assert by_num[1].deployed and not by_num[2].deployed


def test_partial_merged_half_unions_with_last_cycle():
    """A capped/half-failed merged half (complete False) adds to, never replaces."""
    responses = [_merged_resp([_merged_node(1, "2026-12-15T01:00:00Z"),
                               _merged_node(2, "2026-12-15T10:00:00Z")]),
                 _merged_resp([_merged_node(3, "2026-12-15T11:00:00Z")], complete=False)]
    p = PrPopulationPoller(query_fn=lambda r: responses.pop(0), now_fn=lambda: _NOW)
    asyncio.run(p.refresh_once(["o/r"]))
    asyncio.run(p.refresh_once(["o/r"]))
    assert _numbers(p) == [1, 2, 3]


def test_undeployed_pr_held_until_prod_has_it():
    """A merged PR the searches stop returning stays while prod lacks it, and
    leaves once a prod deploy covers it — re-judged on each cycle's deploy dates."""
    on_prod = _merged_node(1, "2026-12-15T01:00:00Z")
    waiting = _merged_node(2, "2026-12-15T10:00:00Z")
    responses = [
        _merged_resp([on_prod, waiting]),
        _merged_resp([on_prod]),                                    # #2 fell out of the page
        _merged_resp([on_prod], prod_cutoff="2026-12-15T12:00:00Z"),  # prod caught up
        _merged_resp([on_prod], prod_cutoff="2026-12-15T12:00:00Z"),
    ]
    p = PrPopulationPoller(query_fn=lambda r: responses.pop(0), now_fn=lambda: _NOW)

    asyncio.run(p.refresh_once(["o/r"]))
    asyncio.run(p.refresh_once(["o/r"]))
    assert _numbers(p) == [1, 2]
    assert not {pr.number: pr for pr in p.cached("o/r")}[2].deployed
    asyncio.run(p.refresh_once(["o/r"]))  # deployed now: no longer held
    assert _numbers(p) == [1]
    asyncio.run(p.refresh_once(["o/r"]))
    assert _numbers(p) == [1]


def test_deployed_pr_absent_from_complete_search_ages_out():
    """Only deploying PRs are held: a complete search that drops a PR already
    live everywhere drops it from the board too."""
    responses = [_merged_resp([_merged_node(1, "2026-12-15T01:00:00Z"),
                               _merged_node(9, "2026-12-14T01:00:00Z")]),
                 _merged_resp([_merged_node(1, "2026-12-15T01:00:00Z")])]
    p = PrPopulationPoller(query_fn=lambda r: responses.pop(0), now_fn=lambda: _NOW)
    asyncio.run(p.refresh_once(["o/r"]))
    asyncio.run(p.refresh_once(["o/r"]))
    assert _numbers(p) == [1]


def _search_page(numbers, *, count, next_cursor=None):
    return {"data": {"merged": {
        "issueCount": count,
        "pageInfo": {"hasNextPage": next_cursor is not None, "endCursor": next_cursor},
        "nodes": [_merged_node(n, "2026-12-15T10:00:00Z") for n in numbers]}}}


def test_merged_block_paginates_the_deploy_backlog(monkeypatch):
    """The 50-PR history page is in search order, so on a busy repo (KinDash:
    245 merged in 7 days) it missed most still-deploying PRs. Every PR merged
    from the deploy frontier on is fetched, page by page."""
    import json
    queries = []
    pages = {None: _search_page([1, 2], count=245),            # history: partial page
             "frontier-1": _search_page([2, 3], count=4, next_cursor="c1"),
             "c1": _search_page([4], count=4)}

    def fake_run_gh(args, **kwargs):
        q = args[-1]
        queries.append(q)
        if "merged:>=2026-12-15T02:00:00Z" in q:
            key = "c1" if 'after: "c1"' in q else "frontier-1"
        else:
            key = None
        return subprocess.CompletedProcess(args, 0, json.dumps(pages[key]), "")

    monkeypatch.setattr(pop.gitrepos, "_run_gh", fake_run_gh)
    block = pop._merged_block("o/r", 7, "2026-12-15T02:00:00Z", token=None)
    assert [n["number"] for n in block["nodes"]] == [1, 2, 2, 3, 4]
    assert block["complete"] is True
    assert len(queries) == 3


def test_merged_block_skips_backlog_when_history_page_is_whole(monkeypatch):
    import json
    calls = []

    def fake_run_gh(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, json.dumps(_search_page([1], count=1)), "")

    monkeypatch.setattr(pop.gitrepos, "_run_gh", fake_run_gh)
    frontier = datetime.now(timezone.utc).date().isoformat() + "T00:00:00Z"
    block = pop._merged_block("o/r", 7, frontier, token=None)
    assert len(calls) == 1 and block["complete"] is True


def test_merged_block_failed_search_is_incomplete(monkeypatch):
    def fake_run_gh(args, **kwargs):
        return subprocess.CompletedProcess(args, 1, "", "gh: HTTP 502")

    monkeypatch.setattr(pop.gitrepos, "_run_gh", fake_run_gh)
    block = pop._merged_block("o/r", 7, "2026-12-15T02:00:00Z", token=None)
    assert block == {"nodes": [], "complete": False}


def test_merged_block_backlog_page_cap_is_incomplete(monkeypatch):
    import json

    def fake_run_gh(args, **kwargs):
        return subprocess.CompletedProcess(
            args, 0, json.dumps(_search_page([1], count=999, next_cursor="more")), "")

    monkeypatch.setattr(pop.gitrepos, "_run_gh", fake_run_gh)
    block = pop._merged_block("o/r", 7, "2026-12-15T02:00:00Z", token=None)
    assert block["complete"] is False


def test_fetch_merged_exit_zero_without_body_is_a_miss(monkeypatch):
    def fake_run_gh(args, **kwargs):
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(pop.gitrepos, "_run_gh", fake_run_gh)
    assert pop._fetch_merged("o/r", 7, token=None) is None
