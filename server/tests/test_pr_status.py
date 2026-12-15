from datetime import datetime, timezone, timedelta

from server.github.pr_status import (
    CheckDetail, PullRequestInfo, build_pr_detail_query, build_pr_query,
    parse_pr_detail_response, parse_pr_response,
)


def _resp(alias_to_nodes: dict) -> dict:
    return {"data": {a: {"pullRequests": {"nodes": n}} for a, n in alias_to_nodes.items()}}


def test_from_dict_roundtrips_to_dict():
    # from_dict is the inverse of to_dict so the daemon→edge RPC can rebuild a
    # PullRequestInfo from the wire payload — including the `deployed` flag, which
    # would otherwise silently drop across the remote boundary.
    pr = PullRequestInfo(9, "https://github.com/o/r/pull/9", "open", "passing", "t")
    assert PullRequestInfo.from_dict(pr.to_dict()) == pr
    deployed = PullRequestInfo(9, "u", "merged", "passing", "t", deployed=True)
    assert PullRequestInfo.from_dict(deployed.to_dict()) == deployed
    assert PullRequestInfo.from_dict(deployed.to_dict()).deployed is True


def test_stage_field_roundtrips():
    """stage field survives to_dict → from_dict (RPC round-trip)."""
    pr = PullRequestInfo(42, "https://github.com/o/r/pull/42", "open", "passing", "t",
                         stage="ready")
    roundtripped = PullRequestInfo.from_dict(pr.to_dict())
    assert roundtripped.stage == "ready"
    # Default stage is empty string
    pr_no_stage = PullRequestInfo(43, "u", "open", "passing", "t")
    assert pr_no_stage.stage == ""
    assert PullRequestInfo.from_dict(pr_no_stage.to_dict()).stage == ""
    # Absent key in wire dict → default empty string
    d = pr.to_dict()
    del d["stage"]
    assert PullRequestInfo.from_dict(d).stage == ""


def _pr(number, state, *, draft=False, rollup="SUCCESS", updated="2026-06-22T10:00:00Z"):
    # Non-merged PRs only — `mergedAt` is absent here; use `_merged_pr` for MERGED-state cases.
    commit = {"commit": {"statusCheckRollup": {"state": rollup} if rollup else None}}
    return {
        "number": number, "url": f"https://github.com/o/r/pull/{number}",
        "title": f"PR {number}", "state": state, "isDraft": draft,
        "updatedAt": updated, "commits": {"nodes": [commit]},
    }


def test_build_query_empty_is_blank():
    assert build_pr_query([]) == ""


def test_build_query_aliases_each_pair():
    q = build_pr_query([("steiner385/viberpit", "ccswitch/foo-abc")])
    assert "r0: repository(" in q
    assert '"steiner385"' in q and '"viberpit"' in q
    assert '"ccswitch/foo-abc"' in q
    assert "statusCheckRollup" in q


def test_parse_open_passing():
    pairs = [("o/r", "br")]
    out = parse_pr_response(_resp({"r0": [_pr(7, "OPEN", rollup="SUCCESS")]}), pairs)
    info = out[("o/r", "br")]
    assert info == PullRequestInfo(
        7, "https://github.com/o/r/pull/7", "open", "passing", "PR 7",
        updated_at="2026-06-22T10:00:00Z",
        stage="ready",
    )


def test_parse_populates_head_ref():
    """The PR's head branch (headRefName) is parsed onto PullRequestInfo so PR
    Doctor can dispatch on population PRs (keyed by repo only, no branch)."""
    pairs = [("o/r", "br")]
    node = _pr(7, "OPEN")
    node["headRefName"] = "feature/x"
    out = parse_pr_response(_resp({"r0": [node]}), pairs)
    assert out[("o/r", "br")].head_ref == "feature/x"


def test_head_ref_defaults_empty_and_roundtrips():
    pr = PullRequestInfo(9, "u", "open", "passing", "t", head_ref="ccswitch/x")
    assert PullRequestInfo.from_dict(pr.to_dict()).head_ref == "ccswitch/x"
    assert PullRequestInfo(9, "u", "open", "passing", "t").head_ref == ""


def test_parse_state_classification():
    pairs = [("o/r", "br")]
    draft = parse_pr_response(_resp({"r0": [_pr(1, "OPEN", draft=True)]}), pairs)[("o/r", "br")]
    merged = parse_pr_response(_resp({"r0": [_pr(2, "MERGED")]}), pairs)[("o/r", "br")]
    closed = parse_pr_response(_resp({"r0": [_pr(3, "CLOSED")]}), pairs)[("o/r", "br")]
    assert (draft.state, merged.state, closed.state) == ("draft", "merged", "closed")


def test_parse_checks_classification():
    pairs = [("o/r", "br")]
    def checks(rollup):
        return parse_pr_response(_resp({"r0": [_pr(1, "OPEN", rollup=rollup)]}), pairs)[("o/r", "br")].checks
    assert checks("SUCCESS") == "passing"
    assert checks("FAILURE") == "failing"
    assert checks("ERROR") == "failing"
    assert checks("PENDING") == "pending"
    assert checks(None) == "none"


def test_parse_picks_most_relevant_pr():
    # An open PR outranks a merged one even if the merged is newer.
    pairs = [("o/r", "br")]
    nodes = [
        _pr(2, "MERGED", updated="2026-06-22T12:00:00Z"),
        _pr(1, "OPEN", updated="2026-06-22T09:00:00Z"),
    ]
    out = parse_pr_response(_resp({"r0": nodes}), pairs)
    assert out[("o/r", "br")].number == 1


def test_parse_no_prs_omits_key():
    out = parse_pr_response(_resp({"r0": []}), [("o/r", "br")])
    assert ("o/r", "br") not in out


def test_parse_tolerates_missing_alias():
    out = parse_pr_response({"data": {}}, [("o/r", "br")])
    assert out == {}


def _resp_full(alias: str, pr_nodes: list, deploy_nodes: list) -> dict:
    return {"data": {alias: {
        "pullRequests": {"nodes": pr_nodes},
        "deployments": {"nodes": deploy_nodes},
    }}}


def _merged_pr(number, *, merged_at):
    pr = _pr(number, "MERGED")
    pr["mergedAt"] = merged_at
    return pr


def _deploy(commit_date, *, status="SUCCESS", env="production"):
    return {
        "latestEnvironment": env,
        "commitOid": "deadbeef",
        "latestStatus": {"state": status} if status else None,
        "commit": {"committedDate": commit_date},
    }


def test_build_query_includes_deployments_and_merged_at():
    q = build_pr_query([("o/r", "br")])
    # Query now fetches all envs (no environment filter) and includes latestEnvironment
    assert "deployments(" in q
    assert "latestEnvironment" in q
    assert 'environments: ["production"]' not in q
    assert "mergedAt" in q


def test_deployed_true_when_merged_before_active_deploy():
    pairs = [("o/r", "br")]
    resp = _resp_full(
        "r0",
        [_merged_pr(5, merged_at="2026-06-22T10:00:00Z")],
        [_deploy("2026-06-22T12:00:00Z")],
    )
    assert parse_pr_response(resp, pairs)[("o/r", "br")].deployed is True


def test_not_deployed_when_merged_after_active_deploy():
    pairs = [("o/r", "br")]
    resp = _resp_full(
        "r0",
        [_merged_pr(5, merged_at="2026-06-22T13:00:00Z")],
        [_deploy("2026-06-22T12:00:00Z")],
    )
    assert parse_pr_response(resp, pairs)[("o/r", "br")].deployed is False


def test_not_deployed_when_no_deployments():
    pairs = [("o/r", "br")]
    resp = _resp_full("r0", [_merged_pr(5, merged_at="2026-06-22T10:00:00Z")], [])
    assert parse_pr_response(resp, pairs)[("o/r", "br")].deployed is False


def test_not_deployed_when_pr_open():
    pairs = [("o/r", "br")]
    resp = _resp_full("r0", [_pr(5, "OPEN")], [_deploy("2026-06-22T12:00:00Z")])
    assert parse_pr_response(resp, pairs)[("o/r", "br")].deployed is False


def test_not_deployed_when_pr_closed():
    pairs = [("o/r", "br")]
    resp = _resp_full("r0", [_pr(5, "CLOSED")], [_deploy("2026-06-22T12:00:00Z")])
    assert parse_pr_response(resp, pairs)[("o/r", "br")].deployed is False


def test_active_deploy_ignores_non_success_status():
    # Newest deploy is still in-progress; the older SUCCESS one is the active commit.
    pairs = [("o/r", "br")]
    resp = _resp_full(
        "r0",
        [_merged_pr(5, merged_at="2026-06-22T10:00:00Z")],
        [_deploy("2026-06-22T14:00:00Z", status="IN_PROGRESS"),
         _deploy("2026-06-22T11:00:00Z", status="SUCCESS")],
    )
    assert parse_pr_response(resp, pairs)[("o/r", "br")].deployed is True


def test_deployed_defaults_false_in_dict():
    info = PullRequestInfo(1, "u", "open", "none", "t")
    assert info.to_dict()["deployed"] is False


def test_parse_populates_parity_fields():
    pairs = [("o/r", "br")]
    node = {
        "number": 7, "url": "https://github.com/o/r/pull/7", "title": "PR 7",
        "state": "OPEN", "isDraft": False, "updatedAt": "2026-06-22T10:00:00Z",
        "headRefOid": "deadbeef",
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {
            "state": "PENDING",
            "contexts": {"nodes": [
                {"__typename": "CheckRun", "name": "ci", "conclusion": "SUCCESS"},
                {"__typename": "StatusContext", "context": "deploy", "state": "PENDING"},
            ]},
        }}}]},
    }
    out = parse_pr_response(_resp({"r0": [node]}), pairs)[("o/r", "br")]
    assert out.head_sha == "deadbeef"
    assert out.is_draft is False and out.merged is False
    assert out.updated_at == "2026-06-22T10:00:00Z"
    assert CheckDetail(name="ci", conclusion="success") in out.checks_detail
    assert CheckDetail(name="deploy", conclusion="pending") in out.checks_detail


def _pr_with_merge_state(number, state, *, draft=False, rollup="SUCCESS",
                          merge_state_status=None, merged_at=None,
                          updated="2026-06-22T10:00:00Z"):
    """Build a PR node with optional mergeStateStatus and mergedAt."""
    commit = {"commit": {"statusCheckRollup": {"state": rollup} if rollup else None}}
    node = {
        "number": number, "url": f"https://github.com/o/r/pull/{number}",
        "title": f"PR {number}", "state": state, "isDraft": draft,
        "updatedAt": updated, "commits": {"nodes": [commit]},
    }
    if merge_state_status is not None:
        node["mergeStateStatus"] = merge_state_status
    if merged_at is not None:
        node["mergedAt"] = merged_at
    return node


def test_stage_computed_for_open_prs():
    """parse_pr_response sets stage correctly for open PRs in all three stage buckets."""
    pairs = [("o/r", "br")]

    # passing + clean → ready
    out = parse_pr_response(_resp({"r0": [
        _pr_with_merge_state(1, "OPEN", rollup="SUCCESS", merge_state_status="CLEAN")
    ]}), pairs)
    assert out[("o/r", "br")].stage == "ready"

    # pending → ci
    out = parse_pr_response(_resp({"r0": [
        _pr_with_merge_state(2, "OPEN", rollup="PENDING")
    ]}), pairs)
    assert out[("o/r", "br")].stage == "ci"

    # failing → parked
    out = parse_pr_response(_resp({"r0": [
        _pr_with_merge_state(3, "OPEN", rollup="FAILURE")
    ]}), pairs)
    assert out[("o/r", "br")].stage == "parked"

    # draft → parked
    out = parse_pr_response(_resp({"r0": [
        _pr_with_merge_state(4, "OPEN", draft=True, rollup="SUCCESS")
    ]}), pairs)
    assert out[("o/r", "br")].stage == "parked"

    # passing + DIRTY → parked
    out = parse_pr_response(_resp({"r0": [
        _pr_with_merge_state(5, "OPEN", rollup="SUCCESS", merge_state_status="DIRTY")
    ]}), pairs)
    assert out[("o/r", "br")].stage == "parked"


def test_stage_computed_for_merged_pr():
    """parse_pr_response sets stage='merged' for a recently merged PR."""
    pairs = [("o/r", "br")]
    # Merged 2 days ago — within 7-day retention window → 'merged'
    recent_merged_at = (
        datetime.now(timezone.utc) - timedelta(days=2)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = parse_pr_response(_resp({"r0": [
        _pr_with_merge_state(6, "MERGED", merged_at=recent_merged_at)
    ]}), pairs)
    assert out[("o/r", "br")].stage == "merged"


def test_stage_empty_for_old_merged_pr():
    """parse_pr_response sets stage='' for a merged PR outside the retention window."""
    pairs = [("o/r", "br")]
    # Merged 10 days ago — outside 7-day retention window → ''
    old_merged_at = (
        datetime.now(timezone.utc) - timedelta(days=10)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = parse_pr_response(_resp({"r0": [
        _pr_with_merge_state(7, "MERGED", merged_at=old_merged_at)
    ]}), pairs)
    assert out[("o/r", "br")].stage == ""


def test_pull_request_info_parity_fields_roundtrip():
    pr = PullRequestInfo(
        number=9, url="u", state="open", checks="passing", title="t",
        head_sha="abc123", is_draft=False, merged=False,
        updated_at="2026-06-22T10:00:00Z",
        checks_detail=(CheckDetail(name="ci", conclusion="success"),),
    )
    back = PullRequestInfo.from_dict(pr.to_dict())
    assert back == pr
    assert back.head_sha == "abc123"
    assert back.checks_detail[0].name == "ci"
    # Defaults still round-trip (older payloads without the new keys):
    legacy = PullRequestInfo.from_dict(
        {"number": 1, "url": "u", "state": "open", "checks": "none", "title": "t"}
    )
    assert legacy.head_sha == "" and legacy.checks_detail == ()


def test_pull_request_info_repo_round_trips():
    info = PullRequestInfo(
        number=7, url="https://github.com/o/n/pull/7", state="open",
        checks="passing", title="t", repo="o/n",
    )
    d = info.to_dict()
    assert d["repo"] == "o/n"
    assert PullRequestInfo.from_dict(d).repo == "o/n"


def test_pull_request_info_repo_defaults_empty_for_old_payload():
    # An old daemon payload has no "repo" key — from_dict must tolerate it.
    d = {"number": 1, "url": "u", "state": "open", "checks": "none"}
    assert PullRequestInfo.from_dict(d).repo == ""


from server.github.pr_status import (
    build_population_merged_query, build_population_open_query, parse_population_response,
)


def test_build_population_open_query_scopes_to_repo():
    q = build_population_open_query("steiner385/viberpit")
    assert 'repository(owner: "steiner385", name: "viberpit")' in q
    assert "pullRequests(states: OPEN" in q
    assert "statusCheckRollup" in q  # shared node fields are present


def test_build_population_merged_query_scopes_to_repo_and_date():
    q = build_population_merged_query("steiner385/viberpit", "2026-06-18")
    assert 'repo:steiner385/viberpit is:pr is:merged merged:>=2026-06-18' in q
    assert "statusCheckRollup" in q  # shared node fields are present


def test_population_open_and_merged_queries_are_separate_documents():
    """Regression (cairnea/KinDash pipeline blank): both halves select the full
    _PR_NODE_FIELDS (files + check contexts), and for a big repo the COMBINED
    document exceeded GitHub's edge timeout and 504'd every poll — no usable data,
    repo silently absent from the board. The open-PR block and the merged-PR search
    must therefore never share one GraphQL document."""
    open_q = build_population_open_query("o/r")
    merged_q = build_population_merged_query("o/r", "2026-06-18")
    assert "merged: search(" not in open_q
    assert "pullRequests(states: OPEN" not in merged_q
    assert "repo: repository(" not in merged_q


def test_pr_node_fields_include_created_at_and_merge_commit():
    """createdAt + mergeCommit.oid are timeline waypoints (SPEC §2); both the
    per-branch and population queries share _PR_NODE_FIELDS, so both carry them."""
    per_branch = build_pr_query([("o/r", "br")])
    population = build_population_open_query("o/r")
    for q in (per_branch, population):
        assert "createdAt" in q
        assert "mergeCommit { oid }" in q


def test_created_at_and_merge_commit_sha_roundtrip():
    pr = PullRequestInfo(
        7, "u", "merged", "passing", "t",
        created_at="2026-07-11T00:00:00Z", merge_commit_sha="deadbeef",
    )
    back = PullRequestInfo.from_dict(pr.to_dict())
    assert back.created_at == "2026-07-11T00:00:00Z"
    assert back.merge_commit_sha == "deadbeef"
    # Old payload lacking the keys defaults to empty strings.
    d = {"number": 1, "url": "u", "state": "open", "checks": "none"}
    info = PullRequestInfo.from_dict(d)
    assert info.created_at == "" and info.merge_commit_sha == ""


def test_to_info_parses_created_at_and_merge_commit():
    recent = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    response = {"data": {
        "repo": {"deployments": {"nodes": []}, "pullRequests": {"nodes": []}},
        "merged": {"nodes": [
            {"number": 9, "url": "u9", "title": "m", "state": "MERGED",
             "isDraft": False, "updatedAt": recent, "mergedAt": recent,
             "createdAt": "2026-07-01T00:00:00Z",
             "mergeCommit": {"oid": "abc123"},
             "headRefOid": "def", "mergeStateStatus": None,
             "commits": {"nodes": []}},
        ]},
    }}
    prs = parse_population_response(response, "o/n")
    pr = {p.number: p for p in prs}[9]
    assert pr.created_at == "2026-07-01T00:00:00Z"
    assert pr.merge_commit_sha == "abc123"


def test_parse_population_response_sets_repo_and_buckets_open_and_merged():
    # Merged 2 days ago (relative to now) so it stays within derive_merged_stage's
    # retention window on any wall-clock date — a hardcoded date here was a time-bomb.
    recent = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    response = {"data": {
        "repo": {
            "deployments": {"nodes": []},
            "pullRequests": {"nodes": [
                {"number": 10, "url": "u10", "title": "open one", "state": "OPEN",
                 "isDraft": False, "updatedAt": "2026-06-25T00:00:00Z", "mergedAt": None,
                 "headRefOid": "abc", "mergeStateStatus": "CLEAN",
                 "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS",
                   "contexts": {"nodes": []}}}}]}},
            ]},
        },
        "merged": {"nodes": [
            {"number": 9, "url": "u9", "title": "merged one", "state": "MERGED",
             "isDraft": False, "updatedAt": recent,
             "mergedAt": recent, "headRefOid": "def",
             "mergeStateStatus": None, "commits": {"nodes": []}},
        ]},
    }}
    prs = parse_population_response(response, "o/n")
    by_num = {p.number: p for p in prs}
    assert by_num[10].repo == "o/n"
    assert by_num[10].stage == "ready"          # open, passing, clean → ready
    assert by_num[10].state == "open"
    assert by_num[9].state == "merged"
    assert by_num[9].stage == "merged"          # merged within retention


def test_pull_request_info_eta_round_trips():
    from server.github.pr_status import PullRequestInfo
    info = PullRequestInfo(number=1, url="u", state="open", checks="pending", title="t",
                           eta_seconds=120, eta_percent=46, eta_overdue=False)
    d = info.to_dict()
    assert d["eta_seconds"] == 120 and d["eta_percent"] == 46 and d["eta_overdue"] is False
    back = PullRequestInfo.from_dict(d)
    assert back.eta_seconds == 120 and back.eta_percent == 46 and back.eta_overdue is False


def test_pull_request_info_eta_defaults_for_old_payload():
    from server.github.pr_status import PullRequestInfo
    d = {"number": 1, "url": "u", "state": "open", "checks": "none"}
    info = PullRequestInfo.from_dict(d)
    assert info.eta_seconds is None and info.eta_percent is None and info.eta_overdue is False


# --- Per-environment deployment supplement (deployments window truncation) ---
# On a 3-deploys-per-merge repo the shared deployments(first:30) window only
# covers ~10 merges, so a low-churn env's (e.g. prod's) newest SUCCESS deploy is
# evicted by qa churn and every merged PR reverts to not-deployed. The fix:
# list the repo's environments, detect classified envs with no SUCCESS inside
# the window, and re-fetch those envs via environment-filtered queries that
# qa churn can't evict.

from server.github.pr_status import (
    build_env_deployments_query, merge_env_deployments, missing_active_envs,
)


def _repo_node(deploy_nodes, env_names, pr_nodes=()):
    return {
        "pullRequests": {"nodes": list(pr_nodes)},
        "deployments": {"nodes": deploy_nodes},
        "environments": {"nodes": [{"name": n} for n in env_names]},
    }


def test_population_query_lists_environments():
    q = build_population_open_query("o/r")
    assert "environments(first: 100)" in q


def test_pr_query_lists_environments():
    q = build_pr_query([("o/r", "br")])
    assert "environments(first: 100)" in q


def test_missing_active_envs_detects_evicted_env():
    # qa churn filled the window; production has no entry at all in it. The
    # unclassified preview env must NOT be supplemented (bounded fan-out).
    node = _repo_node(
        [_deploy("2026-07-18T21:00:00Z", env="kindash / qa")],
        ["kindash / qa", "kindash / production", "pr-123-preview"],
    )
    assert missing_active_envs(node) == ["kindash / production"]


def test_missing_active_envs_empty_when_all_present():
    node = _repo_node(
        [_deploy("2026-07-18T21:00:00Z", env="qa"),
         _deploy("2026-07-18T20:00:00Z", env="production")],
        ["qa", "production"],
    )
    assert missing_active_envs(node) == []


def test_missing_active_envs_failed_latest_counts_as_missing():
    # The window holds only a FAILURE for prod — the newest SUCCESS may lie
    # outside the window, so prod still needs the per-env re-fetch.
    node = _repo_node(
        [_deploy("2026-07-18T21:00:00Z", env="production", status="FAILURE")],
        ["production"],
    )
    assert missing_active_envs(node) == ["production"]


def test_build_env_deployments_query_aliases_repo_and_envs():
    q = build_env_deployments_query(
        [("cairnea/KinDash", ["kindash / production", "kindash / qa"])]
    )
    assert 'r0: repository(owner: "cairnea", name: "KinDash")' in q
    assert 'e0: deployments(environments: ["kindash / production"]' in q
    assert 'e1: deployments(environments: ["kindash / qa"]' in q
    assert "latestEnvironment" in q


def test_build_env_deployments_query_empty_is_blank():
    assert build_env_deployments_query([]) == ""


def test_merge_env_deployments_restores_prod_liveness():
    # End-to-end: main window shows only qa; the supplement carries prod's
    # newest SUCCESS → a merged PR older than that deploy counts as deployed.
    repo_node = _repo_node(
        [_deploy("2026-07-18T21:00:00Z", env="kindash / qa")],
        ["kindash / qa", "kindash / production"],
    )
    response = {"data": {
        "repo": repo_node,
        "merged": {"nodes": [_merged_pr(7, merged_at="2026-07-18T10:00:00Z")]},
    }}
    env_node = {"e0": {"nodes": [_deploy("2026-07-18T20:30:00Z", env="kindash / production")]}}
    merge_env_deployments(repo_node, env_node)
    (pr,) = parse_population_response(response, "o/r")
    assert pr.deployed is True


def test_parse_population_tolerates_null_check_contexts():
    """A GitHub App lacking `checks: read` gets null CheckRun context nodes in
    statusCheckRollup (permission-forbidden contexts null out). Parsing must skip
    the nulls and keep the accessible checks — never crash the whole repo's parse.
    """
    pr_node = {
        "number": 811, "url": "u", "title": "t", "state": "OPEN", "isDraft": False,
        "updatedAt": "2026-09-01T10:00:00Z",
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {
            "state": None,
            "contexts": {"nodes": [
                None, None,
                {"__typename": "CheckRun", "name": "ci", "conclusion": "SUCCESS"},
            ]},
        }}}]},
    }
    resp = {"data": {"repo": {"pullRequests": {"nodes": [pr_node]}},
                     "merged": {"nodes": []}}}
    (pr,) = parse_population_response(resp, "o/r")
    assert pr.number == 811
    assert CheckDetail(name="ci", conclusion="success") in pr.checks_detail


def test_parse_population_carries_each_checks_workflow_run_and_attempt():
    """The run id + current attempt feed ``stage.superseded_failures``: a re-run keeps
    the run id, so they tell a replaced red from a terminal one (KinDash#22707)."""
    assert "workflowRun { databaseId runAttempt }" in build_population_open_query("o/r")
    run = {"databaseId": 48593234460, "runAttempt": 2}
    pr_node = {
        "number": 22707, "url": "u", "title": "t", "state": "OPEN", "isDraft": False,
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {
            "state": "FAILURE",
            "contexts": {"nodes": [
                {"__typename": "CheckRun", "name": "ci", "conclusion": "FAILURE",
                 "completedAt": "2026-12-10T17:11:43Z", "checkSuite": {"workflowRun": run}},
                {"__typename": "StatusContext", "context": "legacy", "state": "SUCCESS"},
            ]},
        }}}]},
    }
    resp = {"data": {"repo": {"pullRequests": {"nodes": [pr_node]}}, "merged": {"nodes": []}}}
    (pr,) = parse_population_response(resp, "o/r")
    ci, legacy = pr.checks_detail
    assert (ci.run_id, ci.run_attempt) == (48593234460, 2)
    assert (legacy.run_id, legacy.run_attempt) == (None, None)
    assert CheckDetail.from_dict(ci.to_dict()) == ci


def test_build_pr_detail_query_embeds_owner_name_and_number():
    q = build_pr_detail_query("acme/billing", 42)
    assert '"acme"' in q and '"billing"' in q
    assert "pullRequest(number: 42)" in q
    assert "mergeable" in q and "reviews(last: 20)" in q


def test_parse_pr_detail_response_extracts_checks_reviews_mergeable():
    context_nodes = [
        {"__typename": "CheckRun", "name": "lint", "status": "COMPLETED",
         "conclusion": "SUCCESS", "url": "https://example/lint"},
        {"__typename": "StatusContext", "context": "legacy-ci", "state": "PENDING",
         "targetUrl": "https://example/legacy"},
    ]
    rollup = {"contexts": {"nodes": context_nodes}}
    commits = {"nodes": [{"commit": {"statusCheckRollup": rollup}}]}
    pull_request = {
        "mergeable": "MERGEABLE",
        "reviews": {"nodes": [{"author": {"login": "alice"}, "state": "APPROVED"}]},
        "commits": commits,
    }
    resp = {"data": {"repository": {"pullRequest": pull_request}}}
    out = parse_pr_detail_response(resp)
    assert out["mergeable"] == "MERGEABLE"
    assert out["reviews"] == [{"author": "alice", "state": "APPROVED"}]
    assert out["checks"] == [
        {"name": "lint", "status": "COMPLETED", "conclusion": "success",
         "url": "https://example/lint"},
        {"name": "legacy-ci", "status": "COMPLETED", "conclusion": "pending",
         "url": "https://example/legacy"},
    ]


def test_parse_pr_detail_response_missing_pr_degrades_empty():
    assert parse_pr_detail_response({"data": {"repository": {"pullRequest": None}}}) == {
        "checks": [], "reviews": [], "mergeable": None, "threads": []}
    assert parse_pr_detail_response({}) == {
        "checks": [], "reviews": [], "mergeable": None, "threads": []}


def test_build_population_open_query_isolates_deploy_fields():
    """deployments/environments must live in a SEPARATE aliased repository block so
    a forbidden Deployments/Environments permission null-propagates only that alias,
    not the `repo:` block that carries the PR population (issue: blank pipeline)."""
    q = build_population_open_query("o/r")
    assert "deploys: repository(" in q
    repo_block = q[q.index("repo: repository("):q.index("deploys: repository(")]
    assert "pullRequests" in repo_block
    assert "deployments" not in repo_block
    assert "environments" not in repo_block


def test_live_pr_query_reads_one_pr_with_the_shared_node_fields():
    """PR Doctor's pre-dispatch re-check (#2912/#2920): one PR by number,
    selecting the SAME node fields the pollers use so the parsed info classifies
    exactly like a cached snapshot."""
    from server.github.pr_status import _PR_NODE_FIELDS, build_live_pr_query
    q = build_live_pr_query('o/"r', 42)
    assert 'repository(owner: "o", name: "\\"r")' in q
    assert "pullRequest(number: 42)" in q
    assert _PR_NODE_FIELDS in q


def test_parse_live_pr_response_builds_info_or_none():
    from server.github.pr_status import parse_live_pr_response
    node = {"number": 42, "url": "u", "title": "t", "state": "MERGED", "isDraft": False,
            "headRefOid": "abc", "headRefName": "feat/x", "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN", "mergedAt": "2026-09-07T16:31:54Z",
            "commits": {"nodes": [{"commit": {"statusCheckRollup": {
                "state": "SUCCESS", "contexts": {"nodes": [
                    {"__typename": "CheckRun", "name": "ci", "conclusion": "SUCCESS"}]}}}}]}}
    info = parse_live_pr_response({"data": {"repository": {"pullRequest": node}}}, "o/r")
    assert info is not None
    assert (info.number, info.state, info.checks, info.head_sha, info.repo) == (
        42, "merged", "passing", "abc", "o/r")
    assert parse_live_pr_response({"data": {"repository": {"pullRequest": None}}}, "o/r") is None
    assert parse_live_pr_response({}, "o/r") is None


def test_deploy_frontier_is_the_slowest_categorys_newest_cutoff():
    from server.github.pr_status import deploy_frontier

    def dep(env, cutoff, state="SUCCESS"):
        return {"latestEnvironment": env, "commitOid": "c",
                "latestStatus": {"state": state}, "commit": {"committedDate": cutoff}}

    node = {"deployments": {"nodes": [
        dep("kindash / qa", "2026-12-15T18:13:17Z"),
        dep("kindash / admin", "2026-12-15T18:13:17Z"),
        dep("kindash / production", "2026-12-15T02:04:51Z"),
        # a stale env in a category another env keeps current sets nothing
        dep("kindash / admin-production", "2026-08-25T11:31:23Z"),
        dep("preview-123", "2026-01-01T00:00:00Z"),   # unclassified: ignored
    ]}}
    assert deploy_frontier(node) == "2026-12-15T02:04:51Z"
    assert deploy_frontier({"deployments": {"nodes": []}}) is None


def test_build_population_merged_query_pages():
    q = build_population_merged_query("o/r", "2026-12-15T02:04:51Z", after="abc")
    assert 'merged:>=2026-12-15T02:04:51Z' in q
    assert 'after: "abc"' in q
    assert "pageInfo { hasNextPage endCursor }" in q and "issueCount" in q
