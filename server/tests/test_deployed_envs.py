from server.github.pr_status import (
    PullRequestInfo, _active_deploy_dates, _is_deployed_envs, _to_info,
    build_population_open_query,
)


def _merged_pr(number: int, merged_at: str) -> dict:
    return {"number": number, "url": f"u/{number}", "state": "MERGED",
            "mergedAt": merged_at, "mergeCommit": {"oid": "sha"}}


def test_active_deploy_dates_groups_by_env_newest_success():
    node = {"deployments": {"nodes": [
        {"latestEnvironment": "production", "latestStatus": {"state": "SUCCESS"},
         "commit": {"committedDate": "2026-06-20T00:00:00Z"}},
        {"latestEnvironment": "production", "latestStatus": {"state": "SUCCESS"},
         "commit": {"committedDate": "2026-06-10T00:00:00Z"}},  # older, ignored
        {"latestEnvironment": "staging", "latestStatus": {"state": "SUCCESS"},
         "commit": {"committedDate": "2026-06-25T00:00:00Z"}},
        {"latestEnvironment": "qa", "latestStatus": {"state": "FAILURE"},
         "commit": {"committedDate": "2026-06-26T00:00:00Z"}},  # not SUCCESS, ignored
    ]}}
    dates = _active_deploy_dates(node)
    assert dates == {"production": "2026-06-20T00:00:00Z", "staging": "2026-06-25T00:00:00Z"}


def _kindash_dep(env: str, oid: str, committed: str, prs: list[dict]) -> dict:
    return {"latestEnvironment": env, "commitOid": oid,
            "latestStatus": {"state": "SUCCESS"},
            "commit": {"committedDate": committed,
                       "associatedPullRequests": {"nodes": prs}}}


def test_active_deploy_dates_uses_merging_prs_merged_at_not_committed_date():
    # Live KinDash 2026-12-14: the merge queue built 38fee662 (#22923) at 15:37Z
    # but it merged at 22:19Z. Cutting off at committedDate marked every PR
    # merged 15:37–22:19Z (22 of them) "awaiting QA" though QA ran 38fee662.
    node = {"deployments": {"nodes": [_kindash_dep(
        "kindash / qa", "38fee662", "2026-12-14T15:37:03Z",
        [{"mergedAt": "2026-12-14T22:19:35Z", "mergeCommit": {"oid": "38fee662"}}],
    )]}}
    dates = _active_deploy_dates(node)
    assert dates == {"kindash / qa": "2026-12-14T22:19:35Z"}
    # #22876 merged 15:41Z, before #22923 — it IS on QA.
    assert _is_deployed_envs({"mergedAt": "2026-12-14T15:41:36Z"}, "merged", dates) == (
        "kindash / qa",)


def test_active_deploy_dates_ignores_associated_pr_that_did_not_merge_the_commit():
    # A commit can be associated with PRs that merely contain it (e.g. an open PR
    # branched from it); only the PR whose merge commit IS the deployed commit
    # dates the cutoff. Otherwise fall back to committedDate.
    node = {"deployments": {"nodes": [_kindash_dep(
        "qa", "abc", "2026-06-20T00:00:00Z",
        [{"mergedAt": None, "mergeCommit": None},
         {"mergedAt": "2026-06-29T00:00:00Z", "mergeCommit": {"oid": "other"}}],
    )]}}
    assert _active_deploy_dates(node) == {"qa": "2026-06-20T00:00:00Z"}


def test_deploy_node_selection_fetches_the_merging_pr():
    q = build_population_open_query("o/r")
    assert "associatedPullRequests" in q and "mergedAt" in q


def test_is_deployed_envs_membership_by_merged_at():
    pr = {"mergedAt": "2026-06-15T00:00:00Z"}
    dates = {"production": "2026-06-20T00:00:00Z", "staging": "2026-06-10T00:00:00Z"}
    # live in production (merged 06-15 ≤ prod deploy 06-20); NOT staging (06-15 > 06-10)
    assert _is_deployed_envs(pr, "merged", dates) == ("production",)


def test_is_deployed_envs_empty_for_open():
    assert _is_deployed_envs({"mergedAt": None}, "open", {"production": "x"}) == ()


def test_pullrequestinfo_deployed_bool_tracks_production_env():
    pr = PullRequestInfo(number=1, url="u", state="merged", checks="passing", title="t",
                         deployed=True, deployed_envs=("qa", "production"))
    d = pr.to_dict()
    assert d["deployed_envs"] == ["qa", "production"]
    assert d["deployed"] is True
    back = PullRequestInfo.from_dict(d)
    assert back.deployed_envs == ("qa", "production")
    assert back.deployed is True


def test_to_info_deployed_true_for_namespaced_production():
    # Regression: "kindash / production" must set deployed=True (old exact-match
    # "production" in deployed_envs missed it → 49-stuck "awaiting prod" tile).
    pr = _merged_pr(1, "2026-06-15T00:00:00Z")
    dates = {"kindash / production": "2026-06-20T00:00:00Z"}
    info = _to_info(pr, dates)
    assert info.deployed_envs == ("kindash / production",)
    assert info.deployed is True


def test_to_info_admin_production_does_not_satisfy_deployed():
    # admin-production is the admin bucket, not main prod: it must NOT flip the
    # main-prod ``deployed`` bool (a PR only in admin-prod is still awaiting prod).
    pr = _merged_pr(2, "2026-06-15T00:00:00Z")
    dates = {"kindash / admin-production": "2026-06-20T00:00:00Z"}
    info = _to_info(pr, dates)
    assert info.deployed_envs == ("kindash / admin-production",)
    assert info.deployed is False


def test_population_query_unfiltered_deployments_with_latest_environment():
    q = build_population_open_query("o/r")
    assert "latestEnvironment" in q
    assert 'environments: ["production"]' not in q
