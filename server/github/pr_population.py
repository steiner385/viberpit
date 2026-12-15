"""PrPopulationPoller — background cache of the FULL PR population per repo.

Sibling of PrStatusPoller, but keyed by repo (not (repo, branch)): it sweeps
every open + recently-merged PR in each watched repo so the Pipeline board can
show PRs that have no ViberPit session. Stage/checks/state come from the shared
classifier (parse_population_response → _to_info); this module adds no PR logic.
"""
from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import logging
import random
import subprocess
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Union

from viberpit import gitrepos
from server.aio import cancel_and_reap
from server.db.transient import is_transient_db_failure
from server.time_iso import parse_iso_utc
from server.github import app_auth
from server.pm.gh_mutations import partial_not_found_reply
from .api_budget import PriorityGate
from .host_failures import (
    is_repo_not_found,
    is_transient_github_edge_failure,
    log_gh_failure,
)
from .main_tip import MainTip, build_main_tip_query, parse_main_tip_response
from .merge_queue import build_merge_queue_query, parse_merge_queue_response
from .pr_status import (
    PullRequestInfo,
    build_env_deployments_query,
    build_eta_checks_query,
    build_population_merged_query,
    build_population_open_query,
    deploy_frontier,
    merge_env_deployments,
    missing_active_envs,
    parse_eta_checks_response,
    parse_merge_group_response,
    parse_population_response,
)

log = logging.getLogger(__name__)


def _log_best_effort_failure(event: str, exc: BaseException) -> None:
    """Log a swallowed best-effort DB write: INFO for a connectivity blip, else WARNING.

    The write is retried next cycle, so a transient DB outage loses nothing and
    must not file an auto-error (#2792); a real defect keeps its traceback.
    """
    if is_transient_db_failure(exc):
        log.info("%s transiently (%s); retrying next cycle", event, type(exc).__name__)
    else:
        log.warning(event, exc_info=exc)

# ETA fields carried across a failed refresh for stale-while-revalidate (#671).
# eta_stale is set separately (True on re-serve); eta_updated_at rides along so
# the UI can render "~3h (from 2h ago)".
_ETA_STALE_FIELDS = (
    "eta_seconds", "eta_low_seconds", "eta_high_seconds",
    "eta_percent", "eta_overdue", "eta_updated_at",
)


# How long a merged PR that is still deploying stays tracked past the search
# windows. Bounds the carry for an env that stopped deploying for good.
_CARRY_MAX_DAYS = 30


def _merged_since(retention_days: int) -> str:
    since = datetime.now(timezone.utc) - timedelta(days=retention_days)
    return since.date().isoformat()


def _run_population_graphql(
    query: str, token: str | None,
) -> tuple[dict, subprocess.CompletedProcess[str]]:
    """Run one ``gh api graphql`` call, returning ``(response, proc)``.

    ``response`` is the parsed JSON body (``{}`` if it didn't parse); ``proc``
    is the raw completed process so callers can inspect ``returncode``/``stderr``.
    """
    proc = gitrepos._run_gh(["api", "graphql", "-f", f"query={query}"], token=token)
    try:
        response = json.loads(proc.stdout or "{}")
    except (json.JSONDecodeError, TypeError):
        response = {}
    return (response if isinstance(response, dict) else {}), proc


def _default_query(repo: str, retention_days: int) -> dict:
    """Fetch one repo's PR population as TWO separate ``gh api graphql`` calls —
    open PRs + deploys, then recently-merged PRs — merged into the single
    ``{"data": {"repo", "deploys"/folded, "merged"}}`` shape
    ``parse_population_response`` expects.

    Split (rather than one combined document) because both halves select the
    full, expensive ``_PR_NODE_FIELDS`` (files + check contexts) — for a big
    enough repo the combined document's execution time exceeds GitHub's edge
    timeout and the whole request 504s with no usable data at all, silently
    emptying that repo from the pipeline board every cycle (verified live
    against ``cairnea/KinDash``: the combined query 504s 100% of the time;
    each half alone comfortably succeeds). See
    :func:`server.github.pr_status.build_population_merged_query`.

    The OPEN half is the fatal one (no PRs at all without it, same as
    before the split). The MERGED half is best-effort: on failure this
    degrades to "no recently-merged PRs this cycle" rather than blanking the
    whole repo, and is retried again next poll cycle.
    """
    owner = repo.split("/", 1)[0]
    token = app_auth.token_for_owner(owner)

    open_query = build_population_open_query(repo)
    response, proc = _run_population_graphql(open_query, token)
    data = response.get("data") if isinstance(response, dict) else None
    # gh exits non-zero whenever the GraphQL response carries an `errors` array —
    # even when partial `data` is usable. That happens when the App lacks
    # Deployments/Environments/Checks read: the isolated `deploys` alias (and some
    # statusCheckRollup contexts) null out, but the PR population survives. Only
    # treat a non-zero exit as fatal when there is no usable data at all; otherwise
    # degrade gracefully so the pipeline still renders PRs (issue: blank pipeline).
    usable = isinstance(data, dict) and data.get("repo")
    if proc.returncode != 0 and not usable:
        raise gitrepos.GhError(proc.stderr.strip() or "gh api graphql failed")
    if proc.returncode != 0:
        errs = [e.get("message") for e in (response.get("errors") or [])][:3]
        log.warning("pr_population.partial_graphql repo=%s errors=%s", repo, errs)
    _fold_deploys(response)
    _supplement_env_deployments(response, repo, token)

    if not isinstance(response.get("data"), dict):
        response["data"] = {}
    frontier = deploy_frontier(response["data"].get("repo") or {})
    response["data"]["merged"] = _merged_block(repo, retention_days, frontier, token)
    return response


# Page cap for the deploy-backlog search (50 PRs a page). Each page selects the
# full _PR_NODE_FIELDS, so this bounds a stalled prod's cost per poll; a backlog
# beyond it reads ``complete: False`` and the poller carries what it already had.
_BACKLOG_MAX_PAGES = 4


def _merged_block(
    repo: str, retention_days: int, frontier: str | None, token: str | None,
) -> dict:
    """``data.merged`` for ``repo``: ``{"nodes": [...], "complete": bool}``.

    Two searches. History: PRs merged within ``retention_days`` (one page — the
    Merged lane). Backlog: EVERY PR merged at/after the deploy ``frontier``,
    paginated, because those are the PRs still deploying: KinDash merges ~245
    PRs a week, so the one 50-PR history page (in search order, not merge
    order) dropped most of them and the Deploying tile under-counted. The
    backlog search is skipped when the history page already held every match
    from on/after the frontier.

    ``complete`` is False when either search failed or the backlog overran its
    page cap: the poller then keeps the previous cycle's merged rows instead
    of reading "not here" as "gone" (a failed search used to blank every merged
    PR off the board until the next good poll).
    """
    since = _merged_since(retention_days)
    history = _fetch_merged(repo, retention_days, token)
    nodes = list((history or {}).get("nodes") or [])
    complete = history is not None
    history_whole = history is not None and int(history.get("issueCount") or 0) <= len(nodes)
    if frontier and not (history_whole and frontier[:10] >= since):
        backlog, backlog_complete = _fetch_backlog(repo, frontier, token)
        nodes.extend(backlog)
        complete = complete and backlog_complete
    return {"nodes": nodes, "complete": complete}


def _fetch_backlog(repo: str, frontier: str, token: str | None) -> tuple[list, bool]:
    """Every PR merged at/after ``frontier``, up to ``_BACKLOG_MAX_PAGES`` pages.
    Returns ``(nodes, complete)``; a failed page stops with what was read."""
    nodes: list = []
    after: str | None = None
    for _ in range(_BACKLOG_MAX_PAGES):
        page = _search_merged(repo, frontier, token, after)
        if page is None:
            return nodes, False
        nodes.extend(page.get("nodes") or [])
        info = page.get("pageInfo") or {}
        after = info.get("endCursor")
        if not info.get("hasNextPage") or not after:
            return nodes, True
    log.info("pr_population.deploy_backlog_capped repo=%s pages=%d frontier=%s",
             repo, _BACKLOG_MAX_PAGES, frontier)
    return nodes, False


def _fetch_merged(repo: str, retention_days: int, token: str | None) -> dict | None:
    """The retention-window merged-PR search page for ``repo``, or ``None`` if
    the (best-effort) search failed."""
    return _search_merged(repo, _merged_since(retention_days), token)


def _search_merged(
    repo: str, since: str, token: str | None, after: str | None = None,
) -> dict | None:
    """One page of ``build_population_merged_query``, or ``None`` on failure
    (logged here, so callers only decide what a miss means)."""
    query = build_population_merged_query(repo, since, after)
    try:
        response, proc = _run_population_graphql(query, token)
        data = response.get("data")
        merged = data.get("merged") if isinstance(data, dict) else None
        if proc.returncode != 0 and not merged:
            raise gitrepos.GhError(proc.stderr.strip() or "gh api graphql (merged) failed")
        if not isinstance(merged, dict):
            # gh exited 0 with no usable body: a miss like any other, and it used
            # to pass silently as "no merged PRs".
            log.info("pr_population.merged_fetch_empty_body repo=%s", repo)
            return None
        return merged
    except Exception as exc:
        if isinstance(exc, gitrepos.GhError) and is_transient_github_edge_failure(str(exc)):
            # GitHub's own outage, not ours (#1839's read) — this loop retries
            # every poll, so don't also file an auto-error (#2490).
            log.info("pr_population.merged_fetch_unavailable repo=%s: %s", repo, exc)
        else:
            log_gh_failure(
                log, str(exc), "pr_population.merged_fetch_failed repo=%s",
                repo, exc_info=True,
            )
        return None


def _fold_deploys(response: dict) -> None:
    """Merge the isolated ``deploys`` alias back into ``data.repo`` so downstream
    parsing (``parse_population_response`` / ``_supplement_env_deployments``) reads
    deployments/environments from their historic ``data.repo`` location.

    A null ``deploys`` (permission-forbidden) leaves the repo block's PRs
    untouched. ``setdefault`` keeps this a no-op for legacy single-block responses
    that already carry deployments under ``data.repo`` (test fidelity)."""
    data = response.get("data") if isinstance(response, dict) else None
    if not isinstance(data, dict):
        return
    deploys = data.pop("deploys", None)
    repo_node = data.get("repo")
    if isinstance(repo_node, dict) and isinstance(deploys, dict):
        repo_node.setdefault("deployments", deploys.get("deployments"))
        repo_node.setdefault("environments", deploys.get("environments"))


def _supplement_env_deployments(response: dict, repo: str, token: str | None) -> None:
    """Environment-filtered re-fetch for classified envs whose newest SUCCESS
    deploy was evicted from the shared first:30 window by churn in other envs
    (a 3-deploys-per-merge repo covers only ~10 merges per window, so a
    low-churn prod env vanishes and every merged PR reverts to awaiting-prod).
    Best-effort: on failure the response keeps the plain-window behavior."""
    repo_node = ((response.get("data") or {}).get("repo")) or {}
    missing = missing_active_envs(repo_node)
    if not missing:
        return
    query = build_env_deployments_query([(repo, missing)])
    try:
        proc = gitrepos._run_gh(["api", "graphql", "-f", f"query={query}"], token=token)
        if proc.returncode != 0:
            raise gitrepos.GhError(
                proc.stderr.strip() or "gh api graphql (env deployments) failed"
            )
        env_data = (json.loads(proc.stdout or "{}").get("data")) or {}
    except Exception as exc:
        log_gh_failure(
            log, str(exc),
            "pr_population.env_supplement_failed repo='%s' envs='%s'",
            repo, ",".join(missing), exc_info=True,
            demote_edge_failures=True,
        )
        return
    merge_env_deployments(repo_node, env_data.get("r0") or {})


def _default_eta_query(prs: list[tuple[str, int]]) -> dict:
    """Run build_eta_checks_query via gh, grouped by owner so each owner's PRs use
    that owner's App installation token. Responses are merged with aliases remapped
    to the original `prs` index, so parse_eta_checks_response(response, prs) is unchanged."""
    if not prs:
        return {}
    by_owner: dict[str, list[int]] = {}
    for i, (repo, _num) in enumerate(prs):
        by_owner.setdefault(repo.split("/", 1)[0], []).append(i)
    merged: dict[str, Any] = {}
    for owner, idxs in by_owner.items():
        subset = [prs[i] for i in idxs]
        query = build_eta_checks_query(subset)
        token = app_auth.token_for_owner(owner)
        proc = gitrepos._run_gh(["api", "graphql", "-f", f"query={query}"], token=token)
        if proc.returncode != 0:
            raise gitrepos.GhError(proc.stderr.strip() or "gh api graphql (eta) failed")
        sub_data = (json.loads(proc.stdout or "{}").get("data") or {})
        for j, global_i in enumerate(idxs):
            node = sub_data.get(f"r{j}")
            if node is not None:
                merged[f"r{global_i}"] = node
    return {"data": merged}


def _default_merge_queue_query(repos: list[str]) -> dict:
    """Run build_merge_queue_query via gh, grouped by owner so each owner's repos use
    that owner's App installation token. Responses are merged with aliases remapped to
    the original `repos` index, so parse_merge_queue_response(response, repos) is unchanged.
    This is the multi-owner generalisation of the previous first-owner-only shortcut."""
    if not repos:
        return {}
    by_owner: dict[str, list[int]] = {}
    for i, repo in enumerate(repos):
        by_owner.setdefault(repo.split("/", 1)[0], []).append(i)
    merged: dict[str, Any] = {}
    for owner, idxs in by_owner.items():
        subset = [repos[i] for i in idxs]
        query = build_merge_queue_query(subset)
        if not query:
            continue
        token = app_auth.token_for_owner(owner)
        proc = gitrepos._run_gh(["api", "graphql", "-f", f"query={query}"], token=token)
        if proc.returncode == 0:
            sub_data = (json.loads(proc.stdout or "{}").get("data") or {})
        elif (partial := partial_not_found_reply(proc, len(subset))) is not None:
            # A deleted repo in the owner's batch: keep every live alias.
            sub_data = partial[0]
        else:
            raise gitrepos.GhError(proc.stderr.strip() or "gh api graphql (merge queue) failed")
        for j, global_i in enumerate(idxs):
            node = sub_data.get(f"r{j}")
            if node is not None:
                merged[f"r{global_i}"] = node
    return {"data": merged}


def _enrich_sync(
    prs_by_repo: dict[str, tuple[PullRequestInfo, ...]],
    checks_by_pr: dict[tuple[str, int], list],
    merge_by_pr: dict[tuple[str, int], dict],
    store,
    compute_pr_eta,
    build_check_groups,
    now: datetime,
    now_iso: str,
    eta_cache: dict[tuple[str, int], dict],
) -> dict[str, tuple[PullRequestInfo, ...]]:
    """The blocking half of ETA enrichment: SQLite reads + pure compute.

    Runs on a worker thread (RC1) — it must not touch the event loop, awaitables,
    or any asyncio primitive. ``eta_cache`` is mutated in place (same dict the
    caller holds as ``self._eta_cache``), so cache behaviour is unchanged.
    """
    result: dict[str, tuple[PullRequestInfo, ...]] = {}
    for repo, prs in prs_by_repo.items():
        enriched = []
        for pr in prs:
            if pr.state in ("open", "draft"):
                key = (repo, pr.number)
                checks = checks_by_pr.get(key, [])
                try:
                    # check_groups always (rows/durations/cost need no history);
                    # ETA/overdue only when a history store is present.
                    groups = build_check_groups(
                        checks, merge_by_pr.get(key, {}), store, repo, now,
                    )
                    fields: dict = {"check_groups": groups}
                    if compute_pr_eta is not None:
                        eta_s, eta_low, eta_high, eta_pct, eta_over = compute_pr_eta(
                            store, repo, checks, now
                        )
                        fields["eta_seconds"] = eta_s
                        fields["eta_low_seconds"] = eta_low
                        fields["eta_high_seconds"] = eta_high
                        fields["eta_percent"] = eta_pct
                        fields["eta_overdue"] = eta_over
                        # Fresh value — clear the stale flag and stamp the
                        # compute time (issue #671).
                        fields["eta_stale"] = False
                        fields["eta_updated_at"] = now_iso
                        if eta_s is not None:
                            eta_cache[key] = {
                                "eta_seconds": eta_s,
                                "eta_low_seconds": eta_low,
                                "eta_high_seconds": eta_high,
                                "eta_percent": eta_pct,
                                "eta_overdue": eta_over,
                                "eta_updated_at": now_iso,
                            }
                    pr = dataclasses.replace(pr, **fields)
                except Exception:
                    log.debug(
                        "pr_population.eta_compute_failed repo=%s pr=%s",
                        repo, pr.number, exc_info=True,
                    )
            enriched.append(pr)
        result[repo] = tuple(enriched)
    return result


def _try_load_store(db_path: str | None):  # type: ignore[return]
    """Return a HistoryStore for db_path, or None if unavailable (file absent/error)."""
    if db_path is None:
        return None
    try:
        from server.pipeline.history import HistoryStore
        return HistoryStore(db_path)
    except Exception:
        return None


def _default_main_tip_query(repos: list[str]) -> dict[str, MainTip]:
    """Each watched repo's default-branch tip (#3733): one aliased query per owner,
    on that owner's App installation token. A deleted repo in an owner's batch keeps
    every live alias (same partial-reply rule as the merge-queue read)."""
    by_owner: dict[str, list[str]] = {}
    for repo in repos:
        by_owner.setdefault(repo.split("/", 1)[0], []).append(repo)
    out: dict[str, MainTip] = {}
    for owner, subset in by_owner.items():
        query = build_main_tip_query(subset)
        if not query:
            continue
        proc = gitrepos._run_gh(["api", "graphql", "-f", f"query={query}"],
                                token=app_auth.token_for_owner(owner))
        if proc.returncode == 0:
            response = json.loads(proc.stdout or "{}")
        elif (partial := partial_not_found_reply(proc, len(subset))) is not None:
            response = {"data": partial[0]}
        else:
            raise gitrepos.GhError(proc.stderr.strip() or "gh api graphql (main tip) failed")
        out.update(parse_main_tip_response(response, subset))
    return out


class PrPopulationPoller:
    def __init__(
        self,
        poll_interval: float = 75.0,
        query_fn: Callable[[str], dict] | None = None,
        *,
        retention_days: int = 7,
        jitter_frac: float = 0.1,
        rng: Callable[[], float] = random.random,
        clock: Callable[[], float] = time.monotonic,
        backoff_base: float | None = None,
        backoff_cap: float = 900.0,
        # ETA enrichment — injectable for tests; None = use defaults
        eta_query_fn: Callable[[list[tuple[str, int]]], dict] | None = None,
        history_store=None,          # HistoryStore | None (pre-built; beats db_path)
        history_db_path: str | None = None,  # fallback: open from this path lazily
        now_fn: Callable[[], datetime] | None = None,
        merge_queue_query_fn: Callable[[list[str]], dict] | None = None,
        merge_queue_sink: Callable[..., Awaitable[None]] | None = None,
        main_tip_query_fn: Callable[[list[str]], dict[str, MainTip]] | None = None,
        main_tip_stale_s: float | None = None,
        # ETA resilience (issue #671) — all injectable for tests.
        api_gate: PriorityGate | None = None,
        eta_gate_timeout: float = 30.0,
        eta_retry_min_s: float = 5.0,
        eta_retry_max_s: float = 30.0,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._poll_interval = poll_interval
        self._retention_days = retention_days
        self._query_fn = query_fn or (lambda repo: _default_query(repo, retention_days))
        self._jitter_frac = jitter_frac
        self._rng = rng
        self._clock = clock
        self._backoff_base = backoff_base if backoff_base is not None else poll_interval
        self._backoff_cap = backoff_cap
        self._fail_count = 0
        self._cooldown_until = 0.0
        self._cache: dict[str, tuple[PullRequestInfo, ...]] = {}
        # repo -> {number: raw merged-PR GraphQL node} last cycle tracked. A miss
        # on the merged half (failed/capped search) re-serves these instead of
        # blanking the Merged and Deploying lanes, and a PR still deploying is
        # held here until every tracked category has it (_with_carried_merged).
        self._merged_nodes: dict[str, dict[int, dict]] = {}
        # repo -> the last refresh_failed reason, so a repo that never once
        # succeeds (e.g. every fetch 504s) still shows up as "sync failing:
        # <reason>" rather than being silently absent from `all()`/`cached()`
        # with no trace beyond a WARNING log line. Cleared on that repo's next
        # successful refresh.
        self._last_error: dict[str, str] = {}
        # Repos already reported gone (#3413): their next miss logs at DEBUG.
        # Cleared on that repo's next success so a later disappearance reports.
        self._repo_gone: set[str] = set()
        self._repos_provider: (
            Callable[[], list[str]] | Callable[[], Awaitable[list[str]]] | None
        ) = None
        self._task: asyncio.Task | None = None
        # ETA
        self._eta_query_fn = eta_query_fn or _default_eta_query
        self._history_store = history_store  # may be None
        self._history_db_path = history_db_path
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._store_init_attempted = history_store is not None
        self._merge_queue_query_fn = merge_queue_query_fn
        self._merge_queue_sink = merge_queue_sink
        # Default-branch tip per repo (#3733) + the clock() it was read at. A read
        # older than ``_main_tip_stale_s`` (the query kept failing) is served as
        # unreadable, never as its last verdict: a stale green is a false green.
        self._main_tip_query_fn = main_tip_query_fn
        self._main_tip_stale_s = (main_tip_stale_s if main_tip_stale_s is not None
                                  else max(300.0, 4 * poll_interval))
        self._main_tips: dict[str, tuple[MainTip, float]] = {}
        # ETA resilience (issue #671): a shared API-budget gate the ETA fetch
        # yields to (best-effort — bounded wait), a single jittered retry on
        # failure, and a per-PR last-good ETA cache for stale-while-revalidate.
        self._api_gate = api_gate
        self._eta_gate_timeout = eta_gate_timeout
        self._eta_retry_min_s = eta_retry_min_s
        self._eta_retry_max_s = eta_retry_max_s
        self._sleep_fn = sleep_fn or asyncio.sleep
        # (repo, number) -> last successfully-computed ETA fields (incl.
        # eta_updated_at). Pruned each cycle to the current open population.
        self._eta_cache: dict[tuple[str, int], dict] = {}
        # --- PrTimeline capture state (SPEC §2) -------------------------------
        # Previous cycle's open-PR stage per (repo, number) — drives the
        # ci → ready|queue first-green transition detection.
        self._prev_stage: dict[tuple[str, int], str] = {}
        # first_green / enqueued waypoints observed live, consumed at merge.
        self._first_green: dict[tuple[str, int], str] = {}
        self._enqueued_iso: dict[tuple[str, int], str] = {}
        # (repo, number) merges already captured this process — avoids
        # re-upserting every cycle (store is first-wins, but skip is cheaper).
        self._merged_captured: set[tuple[str, int]] = set()

    def set_repos_provider(
        self, fn: Union[Callable[[], list[str]], Callable[[], Awaitable[list[str]]]]
    ) -> None:
        self._repos_provider = fn  # type: ignore[assignment]

    async def _resolve_repos(self) -> list[str]:
        if not self._repos_provider:
            return []
        result = self._repos_provider()
        if inspect.isawaitable(result):
            result = await result
        return result or []

    def cached(self, repo: str | None) -> tuple[PullRequestInfo, ...]:
        if not repo:
            return ()
        return self._cache.get(repo, ())

    def all(self) -> dict[str, tuple[PullRequestInfo, ...]]:
        return dict(self._cache)

    def last_error(self, repo: str | None) -> str | None:
        """The most recent refresh failure reason for ``repo``, or ``None`` if
        its last refresh succeeded (or it has never been polled)."""
        if not repo:
            return None
        return self._last_error.get(repo)

    def main_tips(self) -> dict[str, MainTip | None]:
        """``{repo: tip}`` for every watched repo ever read; ``None`` once its
        reading is older than the staleness window (#3733)."""
        now = self._clock()
        return {repo: (tip if now - at <= self._main_tip_stale_s else None)
                for repo, (tip, at) in self._main_tips.items()}

    async def _refresh_main_tips(self, repos: list[str]) -> None:
        """Best-effort: a failed read keeps the previous readings, which age into
        unreadable via ``main_tips``; a successful one replaces them all. Yields to PR-status refreshes like ETA does."""
        if self._main_tip_query_fn is None:
            return
        try:
            if self._api_gate is not None:
                await self._api_gate.wait_until_idle(self._eta_gate_timeout)
            tips = await asyncio.to_thread(self._main_tip_query_fn, repos)
        except Exception as exc:
            if isinstance(exc, gitrepos.GhError) and is_transient_github_edge_failure(str(exc)):
                log.info("pr_population.main_tip_unavailable: %s", exc)
            else:
                log_gh_failure(log, str(exc), "pr_population.main_tip_failed", exc_info=True)
            return
        # A successful read replaces the map: a repo it did not resolve (deleted,
        # empty) makes no claim rather than ageing its old verdict into "blind".
        at = self._clock()
        self._main_tips = {repo: (tip, at) for repo, tip in tips.items()}

    def errors(self) -> dict[str, str]:
        """Every repo whose most recent refresh failed, mapped to the reason."""
        return dict(self._last_error)

    def _store(self):
        """Lazy-initialize the HistoryStore (once only).  Returns None if unavailable."""
        if self._store_init_attempted:
            return self._history_store
        self._store_init_attempted = True
        if self._history_db_path is not None:
            self._history_store = _try_load_store(self._history_db_path)
        else:
            # Use the operational default destination; skip silently when absent.
            try:
                from server.pipeline.history_migrate import default_dest
                self._history_store = _try_load_store(default_dest())
            except Exception:
                self._history_store = None
        return self._history_store

    def history_store(self):
        """Public accessor for the lazily-initialised HistoryStore.

        Returns the HistoryStore instance, or None when the history DB is absent
        or unavailable (e.g. the optional pipeline dependency is not installed).
        Delegates to the internal ``_store()`` method; callers outside this module
        should use this accessor instead of reaching into the protected method.
        """
        return self._store()

    async def _fetch_eta(self, open_keys: list[tuple[str, int]]) -> dict:
        """Fetch ETA checks for ``open_keys``, yielding to higher-priority
        PR-status refreshes and retrying once with jitter (issue #671).

        The ETA fetch is best-effort background work sharing one GitHub-App
        rate-limit budget with pr_poller, so before spending budget it waits
        (bounded) for the shared gate to go idle. On a transient failure it
        sleeps a 5–30 s jittered delay and retries once — most eta_fetch_failed
        events cluster in a brief rate-limit window that a single retry clears.
        The blocking gh call is offloaded to a thread each time.
        """
        async def _one() -> dict:
            if self._api_gate is not None:
                await self._api_gate.wait_until_idle(self._eta_gate_timeout)
            return await asyncio.to_thread(self._eta_query_fn, open_keys)

        try:
            return await _one()
        except Exception:
            span = max(0.0, self._eta_retry_max_s - self._eta_retry_min_s)
            delay = self._eta_retry_min_s + self._rng() * span
            log.info("pr_population.eta_fetch_retry delay=%.1fs", delay)
            await self._sleep_fn(delay)
            return await _one()

    def _apply_stale_eta(
        self, prs_by_repo: dict[str, tuple[PullRequestInfo, ...]]
    ) -> dict[str, tuple[PullRequestInfo, ...]]:
        """Re-serve each open PR's last-good ETA marked ``eta_stale=True``.

        Called when a fresh ETA fetch fails after retry: better a captioned
        estimate than a blank tile. PRs with no cached ETA (never computed) are
        returned untouched (no ETA to show).
        """
        result: dict[str, tuple[PullRequestInfo, ...]] = {}
        for repo, prs in prs_by_repo.items():
            enriched = []
            for pr in prs:
                cached = self._eta_cache.get((repo, pr.number))
                if pr.state in ("open", "draft") and cached:
                    pr = dataclasses.replace(
                        pr, eta_stale=True,
                        **{f: cached[f] for f in _ETA_STALE_FIELDS},
                    )
                enriched.append(pr)
            result[repo] = tuple(enriched)
        return result

    async def _enrich_with_eta(
        self, prs_by_repo: dict[str, tuple[PullRequestInfo, ...]]
    ) -> dict[str, tuple[PullRequestInfo, ...]]:
        """Batch-fetch ETA check timing for all open PRs and replace() the fields.

        Returns prs_by_repo unchanged (same objects) on any error so the board
        always shows data (just without ETA). The network fetch and
        ``_record_group_history`` stay on the event loop (they are genuinely
        async); the SQLite HistoryStore reads and pure compute run on a worker
        thread (RC1 — see ``_enrich_sync``).
        """
        # `store` (pipeline-history DB) may be None — ETA/overdue need it, but the
        # per-check drill-down (check_groups) does not. Do NOT bail on a missing store,
        # or the drill-down silently never appears wherever there's no history DB (prod).
        store = self._store()

        # Collect (repo, number) pairs for open PRs only.
        open_keys: list[tuple[str, int]] = []
        for repo, prs in prs_by_repo.items():
            for pr in prs:
                if pr.state in ("open", "draft"):
                    open_keys.append((repo, pr.number))

        if not open_keys:
            self._eta_cache.clear()
            return prs_by_repo

        # Drop cache entries for PRs no longer open (merged/closed/aged out) so
        # the last-good ETA store stays bounded to the live population.
        live = set(open_keys)
        self._eta_cache = {k: v for k, v in self._eta_cache.items() if k in live}

        try:
            response = await self._fetch_eta(open_keys)
            checks_by_pr = parse_eta_checks_response(response, open_keys)
            merge_by_pr = parse_merge_group_response(response, open_keys)
        except Exception as exc:
            # Fresh fetch failed even after a jittered retry. Rather than blank
            # the board, re-serve each open PR's last-good ETA marked stale
            # (issue #671 — stale-while-revalidate).
            if isinstance(exc, gitrepos.GhError) and is_transient_github_edge_failure(str(exc)):
                # GitHub's own outage, not ours (#1839's read) — this loop
                # retries every tick, so don't also file an auto-error (#1681).
                log.info("pr_population.eta_fetch_unavailable: %s", exc)
            else:
                log_gh_failure(log, str(exc), "pr_population.eta_fetch_failed",
                               exc_info=True)
            return self._apply_stale_eta(prs_by_repo)

        now = self._now_fn()
        now_iso = now.isoformat()

        # Record merge-group run durations + ejects (SPEC §1 — mergeEtaSim
        # substrate). Deduped by group_sha (the batch head-commit oid): several
        # PRs in one merge train share a headCommit, so record each train once.
        # NEVER let a history-write break the poll — swallow + log.
        try:
            await self._record_group_history(merge_by_pr, now)
        except Exception as exc:
            _log_best_effort_failure("pr_population.group_history_failed", exc)

        # build_check_groups is always needed (store-independent). compute_pr_eta needs
        # the history store, so import + run it only when we actually have one.
        try:
            from server.pipeline.checkgroups import build_check_groups
        except Exception:
            log.warning("pr_population.checkgroups_import_failed", exc_info=True)
            return prs_by_repo

        compute_pr_eta: Callable[..., tuple[int | None, int | None, int | None, int | None, bool]] | None = None
        if store is not None:
            try:
                from server.pipeline.eta import compute_pr_eta as _compute_pr_eta
                compute_pr_eta = _compute_pr_eta
            except Exception:
                log.warning("pr_population.eta_import_failed", exc_info=True)

        # SQLite reads + compute are blocking; run them on a worker thread so the
        # daemon's event loop keeps scheduling (RC1). HistoryStore is thread-safe
        # as of P1 Task 1.
        result = await asyncio.to_thread(
            _enrich_sync, prs_by_repo, checks_by_pr, merge_by_pr, store,
            compute_pr_eta, build_check_groups, now, now_iso, self._eta_cache,
        )
        return result

    async def _record_group_history(
        self,
        merge_by_pr: dict[tuple[str, int], dict],
        now: datetime,
    ) -> None:
        """Persist merge-group run durations + ejects (SPEC §1).

        ``merge_by_pr`` is keyed by (repo, number); each value carries the
        train's ``checks`` and ``group_sha`` (batch head-commit oid). PRs in
        the same train share a group_sha, so record each (repo, group_sha)
        once. The store applies the terminal/clean/timestamp guards and dedupes
        on its unique constraints — this method only fans out unique trains.
        """
        from server.pipeline import group_history

        now_iso = now.isoformat()
        seen: set[tuple[str, str]] = set()
        for (repo, _number), entry in merge_by_pr.items():
            group_sha = entry.get("group_sha")
            checks = entry.get("checks") or []
            if not group_sha or not checks:
                continue
            dedupe_key = (repo, group_sha)
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            await group_history.record_group_outcome(
                repo, group_sha, checks, now_iso
            )

    async def _capture_timeline(
        self,
        new_cache: dict[str, tuple[PullRequestInfo, ...]],
        mq_by_repo: dict[str, tuple],
    ) -> None:
        """Capture PrTimeline waypoints from one poll cycle (SPEC §2).

        - first_green_at: an open PR's stage transitions ci → ready (or it enters
          the merge queue) for the FIRST time → remember now (Z-form).
        - enqueued_at: while a PR is observed in the queue, cache the queue
          entry's enqueued_at epoch as Z-form ISO.
        - on a newly-observed merge: upsert_merged_pr with every available
          waypoint, then evict the PR's in-memory state.

        In-memory maps are bounded: keys for PRs no longer present in the
        population (nor still merge-captured) are evicted each cycle.
        """
        from server.pipeline import timeline

        now_iso = self._now_fn().isoformat().replace("+00:00", "Z")

        # 1) Cache enqueued_at from queue observations (epoch → Z-form ISO).
        for repo, entries in mq_by_repo.items():
            for entry in entries:
                epoch = getattr(entry, "enqueued_at", None)
                num = getattr(entry, "pr_number", None)
                if epoch is None or num is None:
                    continue
                key = (repo, int(num))
                if key not in self._enqueued_iso:
                    iso = datetime.fromtimestamp(int(epoch), tz=timezone.utc).isoformat()
                    self._enqueued_iso[key] = iso.replace("+00:00", "Z")

        live_keys: set[tuple[str, int]] = set()
        for repo, prs in new_cache.items():
            for pr in prs:
                key = (repo, pr.number)
                live_keys.add(key)

                if pr.state == "merged":
                    if key in self._merged_captured:
                        continue
                    # merged_at is the required insertion trigger; skip if GitHub
                    # somehow returned a merged PR without it (defensive — the
                    # store's writer-invariant demands a value).
                    merged_at = pr.merged_at
                    if not merged_at:
                        continue
                    await timeline.upsert_merged_pr(
                        repo,
                        pr.number,
                        merged_at=merged_at,
                        title=pr.title or None,
                        url=pr.url or None,
                        merge_commit_sha=pr.merge_commit_sha or None,
                        created_at=pr.created_at or None,
                        first_green_at=self._first_green.get(key),
                        enqueued_at=self._enqueued_iso.get(key),
                    )
                    self._merged_captured.add(key)
                    # Evict consumed waypoints for this PR.
                    self._first_green.pop(key, None)
                    self._enqueued_iso.pop(key, None)
                    self._prev_stage.pop(key, None)
                    continue

                # Open/draft PR — detect the ci → ready|queue first transition.
                # "Left ci" = previously in ci, now advanced past it (ready stage
                # or entered the merge queue). First observation only.
                prev = self._prev_stage.get(key)
                # SPEC §2: green means ci → ready|queue specifically — ci → parked
                # (ci-failed / conflicting) is NOT green and must not record.
                left_ci = prev == "ci" and (pr.stage == "ready" or pr.in_merge_queue)
                if left_ci and key not in self._first_green:
                    self._first_green[key] = now_iso
                self._prev_stage[key] = pr.stage

        # 2) Bound the maps: evict keys for PRs no longer in the population and
        #    not pending a merge capture.
        self._evict_stale(live_keys)

    def _evict_stale(self, live_keys: set[tuple[str, int]]) -> None:
        for store in (self._prev_stage, self._first_green, self._enqueued_iso):
            for key in [k for k in store if k not in live_keys]:
                del store[key]
        # merged_captured retains only keys whose PR is still observed merged;
        # once a merged PR ages out of the population window it's safe to forget.
        self._merged_captured = {k for k in self._merged_captured if k in live_keys}

    def _with_carried_merged(self, repo: str, response: dict) -> tuple[PullRequestInfo, ...]:
        """Parse ``response`` with last cycle's merged PRs folded back in where
        this cycle's merged half did not account for them.

        A merged PR the fresh searches did not return is kept when:
        - the merged half was incomplete (``complete`` False, or no block at
          all — a failed search): absence is no evidence it aged out, so it
          stays while inside the retention window; or
        - it is still deploying (``awaiting_categories``, judged against THIS
          cycle's deploy dates — the raw node is re-parsed, so a deploy that
          landed since moves it on), for up to ``_CARRY_MAX_DAYS``.
        Fresh nodes always win; a carried PR that is now open again is dropped
        by the parser's open-wins dedupe.
        """
        from server.pipeline.deploy_status import awaiting_categories, env_categories_present

        data = response.get("data") if isinstance(response, dict) else None
        if not isinstance(data, dict):
            data = {}
            if isinstance(response, dict):
                response["data"] = data
        block = data.get("merged")
        fresh = [n for n in ((block or {}).get("nodes") or []) if isinstance(n, dict)]
        complete = isinstance(block, dict) and block.get("complete", True) is not False
        fresh_nums = {n.get("number") for n in fresh}
        carried = {num: n for num, n in self._merged_nodes.get(repo, {}).items()
                   if num not in fresh_nums}
        if carried:
            data["merged"] = {**(block or {}), "nodes": [*fresh, *carried.values()]}
        prs = parse_population_response(response, repo)

        now = self._now_fn()
        window_start = now - timedelta(days=self._retention_days)
        carry_start = now - timedelta(days=_CARRY_MAX_DAYS)
        present = env_categories_present(prs)
        drop: set[int] = set()
        for pr in prs:
            if pr.number not in carried or pr.state != "merged":
                continue
            merged_at = parse_iso_utc(pr.merged_at)
            if merged_at is None:
                drop.add(pr.number)
                continue
            keep = (
                (not complete and merged_at >= window_start)
                or (bool(awaiting_categories(pr, present)) and merged_at >= carry_start)
            )
            if not keep:
                drop.add(pr.number)
        kept = tuple(pr for pr in prs if pr.number not in drop)
        merged_now = {pr.number for pr in kept if pr.state == "merged"}
        tracked: dict[int, dict] = dict(carried)
        tracked.update({n["number"]: n for n in fresh if isinstance(n.get("number"), int)})
        self._merged_nodes[repo] = {num: n for num, n in tracked.items() if num in merged_now}
        return kept

    async def refresh_once(self, repos: list[str]) -> bool:
        if not repos:
            return True
        any_ok = False
        any_fail = False
        new_cache: dict[str, tuple[PullRequestInfo, ...]] = {}
        for repo in repos:
            try:
                response = await asyncio.to_thread(self._query_fn, repo)
                new_cache[repo] = self._with_carried_merged(repo, response)
                any_ok = True
                self._last_error.pop(repo, None)
                self._repo_gone.discard(repo)
            except Exception as exc:
                # ``_default_query`` raises ``GhError`` carrying gh's stderr, so
                # a host condition (offline, rate-limited, no credential) is
                # readable here and collapses into the one host record instead
                # of minting a per-repo auto-error issue. A GitHub-side 5xx is
                # neither a host condition nor ours to fix — this loop retries
                # every tick, so filing it at WARNING just re-mints the same
                # non-actionable issue on a schedule (#1681). Anything else
                # keeps reporting at WARNING with repo= exactly as before.
                if isinstance(exc, gitrepos.GhError) and is_transient_github_edge_failure(str(exc)):
                    log.info("pr_population.refresh_unavailable repo=%s: %s",
                             repo, exc)
                elif isinstance(exc, gitrepos.GhError) and is_repo_not_found(str(exc)):
                    # Deleted on GitHub but still watched (an archived session
                    # names it): permanent, not ours to fix, and re-hit every
                    # tick — INFO once per disappearance, never an auto-error
                    # (#3413). ``_last_error`` below still shows it on the board.
                    level = logging.DEBUG if repo in self._repo_gone else logging.INFO
                    self._repo_gone.add(repo)
                    log.log(level, "pr_population.repo_not_found repo=%s", repo)
                else:
                    log_gh_failure(log, str(exc), "pr_population.refresh_failed repo=%s",
                                   repo, exc_info=True)
                any_fail = True
                # Recorded even though the repo keeps its stale cache entry (if
                # any) below — a repo that has NEVER once succeeded has no
                # cache entry to fall back on, so without this it just vanishes
                # from all()/cached() with only a log line to explain why
                # (issue: cairnea/KinDash invisible on the pipeline board).
                self._last_error[repo] = str(exc)
        # Enrich open PRs with ETA (best-effort; never propagates failures).
        if new_cache:
            try:
                new_cache = await self._enrich_with_eta(new_cache)
            except Exception:
                log.warning("pr_population.eta_enrich_failed", exc_info=True)
        mq_by_repo: dict[str, tuple] = {}
        if self._merge_queue_query_fn and self._merge_queue_sink:
            repos_for_mq = list(new_cache.keys()) or repos
            try:
                resp = await asyncio.to_thread(self._merge_queue_query_fn, repos_for_mq)
                by_repo = parse_merge_queue_response(resp, repos_for_mq)
                mq_by_repo = by_repo
                captured_at = int(self._now_fn().timestamp())
                await self._merge_queue_sink(by_repo, captured_at)
            except Exception as exc:
                if isinstance(exc, gitrepos.GhError) and is_transient_github_edge_failure(str(exc)):
                    log.info("pr_population.merge_queue_unavailable: %s", exc)
                else:
                    log_gh_failure(log, str(exc), "pr_population.merge_queue_failed",
                                   exc_info=True)
        await self._refresh_main_tips(repos)
        # Capture PrTimeline waypoints from this cycle's population + queue
        # observations (SPEC §2). Best-effort — NEVER break the poll.
        try:
            await self._capture_timeline(new_cache, mq_by_repo)
        except Exception as exc:
            _log_best_effort_failure("pr_population.timeline_capture_failed", exc)
        self._cache.update(new_cache)
        # Drop entries for repos no longer watched — same bound-the-map rule as
        # `_eta_cache`/`_prev_stage` (`_evict_stale`). For the cache it is also
        # correctness: an unwatched repo's PR list is never refreshed again, yet
        # PR Doctor sweeps `all()` and would judge it from that frozen snapshot
        # (#3731). A watched repo whose fetch failed keeps its last list.
        self._cache = {r: prs for r, prs in self._cache.items() if r in repos}
        self._merged_nodes = {r: n for r, n in self._merged_nodes.items() if r in repos}
        self._last_error = {r: e for r, e in self._last_error.items() if r in repos}
        self._repo_gone &= set(repos)
        self._main_tips = {r: v for r, v in self._main_tips.items() if r in repos}
        if any_fail and not any_ok:
            self._fail_count += 1
            self._cooldown_until = self._clock() + min(
                self._backoff_base * (2 ** (self._fail_count - 1)), self._backoff_cap
            )
            return False
        self._fail_count = 0
        self._cooldown_until = 0.0
        return True

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="pr-population-poller")

    async def stop(self) -> None:
        if self._task is not None:
            await cancel_and_reap(self._task, phase="pr-population-poller")
            self._task = None

    async def _loop(self) -> None:
        while True:
            delay = self._poll_interval * (1 + self._jitter_frac * self._rng())
            if self._clock() < self._cooldown_until:
                delay = max(delay, self._cooldown_until - self._clock())
            await asyncio.sleep(delay)
            repos = await self._resolve_repos()
            await self.refresh_once(repos)
