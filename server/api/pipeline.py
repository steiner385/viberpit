"""Pipeline REST API — the full PR population for the board view.

GET /api/prs → every open + recently-merged PR across watched repos, each
joined to its authoring ViberPit session (or session=null). Requires a verified
identity. Reads the in-memory population cache (cheap); no GitHub call per request.

GET /api/pipeline/repos → per-repo StageModel (ordered nodes derived from
real CI/CD facts). Used by the frontend to render the horizontal stage tracks.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator

from server.audit import record_audit
from server.auth.middleware import current_identity
from server.db import db_session
from server.deploy.client import DeployControllerUnavailable
from server.github import ci_issues
from server.github import pr_files as pr_files_mod
from server.github.pr_status import PR_HUMAN_HOLD, PR_HUMAN_HOLD_UNKNOWN
from server.pm.product_repos import require_active
from server.pipeline.dashboard_state import dashboard_state
from server.pipeline.deploy_status import compute_repo_deploy
from server.api.display_projection import is_display, project_for_display
from server.pipeline.lane_health import (
    controller_deploy_snapshot,
    lane_health_ctx,
    merge_lane_health,
)
from server.pipeline.group_history import (
    _iso_seconds,
    count_group_ejects,
    count_group_runs,
    group_run_samples,
)
from server.pipeline.merge_sim import eject_probability, history_wait_p90
from server.pipeline.notifier import TransitionNotifier
from server.pipeline.timeline import timelines_for, tracked_merged

log = logging.getLogger(__name__)

_EVENTS_INTERVAL_S = 10.0

router = APIRouter(prefix="/api/prs", tags=["pipeline"])


@router.get("")
async def list_prs(
    request: Request,
    _identity: str = Depends(current_identity),
) -> list[dict]:
    orch = request.app.state.sessions
    items = await orch.all_prs()
    return [p.to_dict() for p in items]


@router.get("/{owner}/{name}/{number}")
async def pr_detail(
    owner: str,
    name: str,
    number: int,
    request: Request,
    _identity: str = Depends(current_identity),
) -> dict:
    orch = request.app.state.sessions
    repo = f"{owner}/{name}"
    result = orch.pr_detail(repo, number)
    if inspect.isawaitable(result):
        result = await result
    if result is None:
        raise HTTPException(status_code=404, detail="PR not found")
    if result.get("pr_not_synced"):
        # The repo's population refresh is failing, so "not in the cache" is not
        # evidence the PR doesn't exist. Say why, instead of a bare 404.
        raise HTTPException(
            status_code=502,
            detail=f"PR sync for {repo} is failing: {result.get('syncError') or 'unknown error'}",
        )
    return result


@router.get("/{owner}/{name}/{number}/files")
async def pr_files(
    owner: str,
    name: str,
    number: int,
    max_files: int = Query(pr_files_mod.FILES_MAX, ge=1, le=pr_files_mod.FILES_MAX),
    max_patch_bytes: int = Query(pr_files_mod.PATCH_BYTES_MAX, ge=0,
                                 le=pr_files_mod.PATCH_BYTES_MAX),
    _identity: str = Depends(current_identity),
) -> dict:
    """One PR's changed files and their patches, read live from GitHub and capped
    (``server/github/pr_files.py`` reports every cut under ``cut``). The patch text is
    the PR author's — a caller showing it to a model must frame it as untrusted data."""
    repo = f"{owner}/{name}"
    if not ci_issues.valid_repo(repo):
        raise HTTPException(status_code=422, detail="repo must be 'owner/name'")
    try:
        return await asyncio.to_thread(pr_files_mod.fetch_pr_files, repo, number,
                                       max_files=max_files, max_patch_bytes=max_patch_bytes)
    except pr_files_mod.PrFilesNotFound:
        raise HTTPException(status_code=404, detail="PR not found") from None
    except pr_files_mod.PrFilesError as e:
        raise HTTPException(status_code=502,
                            detail=f"GitHub PR files read for {repo}#{number} failed: {e}") from e


class PrCommentBody(BaseModel):
    body: str = Field(min_length=1, max_length=ci_issues.BODY_MAX_CHARS)


@router.post("/{owner}/{name}/{number}/comments", status_code=201)
async def comment_on_pr(
    owner: str,
    name: str,
    number: int,
    payload: PrCommentBody,
    request: Request,
    identity: str = Depends(current_identity),
) -> dict:
    """Post a comment on a pull request as the operator's gh identity.

    An assistant-token call gets the authorship trailer; the same route called from the
    UI does not (`ci_issues.with_authorship`). A gh failure is a 502 rather than a
    swallowed success — the caller is about to tell a human "I commented".
    """
    repo = f"{owner}/{name}"
    if not ci_issues.valid_repo(repo):
        raise HTTPException(status_code=422, detail="repo must be 'owner/name'")
    await require_active(repo)  # retired repo -> the app's 409 repo_retired
    text = ci_issues.with_authorship(
        payload.body, via=getattr(request.state, "via", None), identity=identity)
    url = await asyncio.to_thread(ci_issues.comment_on_pr, repo, number, text)
    if url is None:
        raise HTTPException(status_code=502, detail="GitHub rejected the comment")
    return {"url": url}


_HOLD_REFUSALS = frozenset({PR_HUMAN_HOLD, PR_HUMAN_HOLD_UNKNOWN})


async def _audit_pr_mutation(request: Request, identity: str, audit_type: str,
                             repo: str, number: int, result: dict, *, ok: bool) -> dict:
    """Write the mutation's audit row (refusals included), then turn a ``hold:human``
    refusal from the orchestrator into a 409 ``{code, error}``. The audit row is its
    own transaction so the 409 cannot roll it back."""
    code = result.get("code")
    detail: dict = {"repo": repo, "number": number, "ok": ok}
    if code:
        detail["code"] = code
    if result.get("error"):
        detail["error"] = str(result["error"])[:500]
    async with db_session() as db:
        await record_audit(db=db, type=audit_type, identity=identity, detail=detail,
                           via=getattr(request.state, "via", None))
    if code in _HOLD_REFUSALS:
        raise HTTPException(status_code=409,
                            detail={"code": code, "error": result.get("error") or ""})
    return result


class PrMergeBody(BaseModel):
    # Squash only: the one merge method every ViberPit path uses (D-15).
    method: Literal["squash"] = "squash"


@router.post("/{owner}/{name}/{number}/merge")
async def merge_pr(
    owner: str,
    name: str,
    number: int,
    payload: PrMergeBody,
    request: Request,
    identity: str = Depends(current_identity),
) -> dict:
    """Squash-merge a PR now (session PR tab). ``{ok, error}`` with gh's stderr on
    failure; 409 ``PR_HUMAN_HOLD`` / ``PR_HUMAN_HOLD_UNKNOWN`` for a held (or
    unverifiable) PR. Not on the assistant allowlist."""
    repo = f"{owner}/{name}"
    if not ci_issues.valid_repo(repo):
        raise HTTPException(status_code=422, detail="repo must be 'owner/name'")
    result = await request.app.state.sessions.merge_pr(repo, number)
    return await _audit_pr_mutation(request, identity, "pr.merge", repo, number, result,
                                    ok=bool(result.get("ok")))


class PrAutoMergeBody(BaseModel):
    enabled: bool


@router.post("/{owner}/{name}/{number}/auto-merge")
async def set_auto_merge(
    owner: str,
    name: str,
    number: int,
    payload: PrAutoMergeBody,
    request: Request,
    identity: str = Depends(current_identity),
) -> dict:
    """``enabled: false`` disables auto-merge (always allowed — the safe direction);
    ``enabled: true`` is ``ready_merge`` (ready + arm squash auto-merge, hold-guarded),
    its result plus ``ok``. Not on the assistant allowlist."""
    repo = f"{owner}/{name}"
    if not ci_issues.valid_repo(repo):
        raise HTTPException(status_code=422, detail="repo must be 'owner/name'")
    orch = request.app.state.sessions
    if not payload.enabled:
        result = await orch.disable_auto_merge(repo, number)
        return await _audit_pr_mutation(request, identity, "pr.auto_merge_disabled",
                                        repo, number, result, ok=bool(result.get("ok")))
    result = await orch.ready_merge(repo, number)
    ok = bool(result.get("autoMergeArmed"))
    await _audit_pr_mutation(request, identity, "pr.ready_merge", repo, number, result,
                             ok=ok)
    return {**result, "ok": ok, "error": result.get("error") or ""}


repos_router = APIRouter(prefix="/api/pipeline", tags=["pipeline"])


@repos_router.get("/repos")
async def list_stage_models(
    request: Request,
    _identity: str = Depends(current_identity),
) -> dict:
    orch = request.app.state.sessions
    models = orch.all_repos_stage_models()
    if inspect.isawaitable(models):
        models = await models
    out = {repo: m.to_dict() for repo, m in models.items()}
    return project_for_display(out) if is_display(request) else out


DeployStatusFn = Callable[[], Awaitable[dict]]


def deploy_status_fn_for(app) -> DeployStatusFn:
    """The frame builder's read of the deploy controller: ``/status`` over the app's
    one client (``server.api.deploy.deploy_client_for``), resolved per call so a
    client stubbed onto ``app.state`` after construction is honoured."""
    from server.api.deploy import deploy_client_for

    async def fetch() -> dict:
        return await deploy_client_for(app).get_status()

    return fetch


async def _controller_status(deploy_status_fn: DeployStatusFn | None) -> dict | None:
    """The deploy controller's raw ``/status`` payload, or ``None``.

    The controller is optional (runner hosts and tests have none) and its socket can
    blip mid-deploy; either way the frame must still build. Shared by the main-lane
    verdict and the synthesized ``deploy`` block (#1548) so both read the same
    snapshot per frame instead of racing two independent fetches.
    """
    if deploy_status_fn is None:
        return None
    try:
        status = await deploy_status_fn()
    except DeployControllerUnavailable:
        return None
    except Exception:
        log.warning("deploy status unreadable — main lane stays blind", exc_info=True)
        return None
    return status if isinstance(status, dict) else None


async def _lane_health_ctx(deploy_status_fn: DeployStatusFn | None) -> dict[str, dict]:
    """Per-repo ``laneHealth`` from the deploy controller's status, or ``{}``."""
    return lane_health_ctx(await _controller_status(deploy_status_fn))


async def _main_tip_ctx(orch) -> dict[str, dict]:
    """Each watched repo's default-branch tip ``laneHealth`` (#3733), or ``{}``.

    Best-effort like the controller read: an orchestrator without the read (a test
    fake) or a daemon blip leaves those repos without a claim, and the frame builds.
    """
    fn = getattr(orch, "main_tip_lane_health", None)
    if fn is None:
        return {}
    try:
        result = fn()
        if inspect.isawaitable(result):
            result = await result
    except Exception:
        log.warning("main tip lane health unreadable", exc_info=True)
        return {}
    return result if isinstance(result, dict) else {}


async def _build_state(orch, deploy_status_fn: DeployStatusFn | None = None) -> dict:
    prs = await orch.all_prs()
    trains = await orch.all_merge_trains()
    queues = await orch.latest_queue_entries()
    models = orch.all_repos_stage_models()
    if inspect.isawaitable(models):
        models = await models
    prs_by_repo: dict[str, list] = {}
    for p in prs:
        prs_by_repo.setdefault(p.pr.repo, []).append(p)
    has_deploy = {
        repo: any(n.kind == "deploy" for n in m.nodes) for repo, m in models.items()
    }
    sim_ctx = await _sim_ctx(list(prs_by_repo))
    controller_status = await _controller_status(deploy_status_fn)
    deploy_ctx, timeline_ctx = await _deploy_ctx(orch, prs_by_repo, controller_status)
    workflow_impact_ctx = await _workflow_impact_ctx(prs_by_repo)
    lane_health = merge_lane_health(await _main_tip_ctx(orch), lane_health_ctx(controller_status))
    cleared = await _queue_cleared_ctx(prs_by_repo)
    return dashboard_state(
        prs_by_repo, queues, trains, has_deploy,
        generated_at=datetime.now(timezone.utc).isoformat(),
        sim_ctx=sim_ctx,
        deploy_ctx=deploy_ctx,
        timeline_ctx=timeline_ctx,
        workflow_impact_ctx=workflow_impact_ctx,
        lane_health_ctx=lane_health,
        queue_cleared_ctx=cleared,
    )


async def _deploy_ctx(
    orch, prs_by_repo: dict[str, list], controller_status: dict | None = None
) -> tuple[dict[str, dict], dict[str, dict[int, dict]]]:
    """Per-repo deploy block + PrTimeline map, gathered once per frame (SPEC §3).

    For each configured + enabled repo: one ``tracked_merged`` store pass →
    ``compute_repo_deploy`` (env-health snapshot from the watcher cache) and,
    from the same rows, the timeline dicts for the merged PRs present in this
    frame. Repos without a deploy config (or disabled) are absent from both
    maps — the frame keeps the stage-model hasDeploy derivation for them.

    ``controller_status`` (the same ``/status`` payload behind ``laneHealth``)
    fills in a ``deploy`` block for the deploy controller's own repo when no
    config already claimed it (#1548) — ViberPit's self-deploy has no
    ``RepoDeployConfig``, so without this its Deploy lane read "not wired"
    while the banner above it was offering "Deploy now" for the same repo.
    """
    configs = await orch.deploy_config_list()
    deploy_ctx: dict[str, dict] = {}
    timeline_ctx: dict[str, dict[int, dict]] = {}
    if configs:
        env_cache = await orch.deploy_status()  # {repo: [{name, liveSha, reachable}, ...]}
        # Merged PR numbers actually present in this frame, per repo.
        merged_in_frame: dict[str, list[int]] = {}
        for repo, plist in prs_by_repo.items():
            nums = [p.pr.number for p in plist if (p.pr.merged or p.pr.state == "merged")]
            if nums:
                merged_in_frame[repo] = nums
        for repo, cfg in configs.items():
            if not cfg.get("enabled", True):
                continue
            rows = await tracked_merged(repo)               # one store pass per repo
            envs = env_cache.get(repo, [])
            deploy_ctx[repo] = compute_repo_deploy(rows, envs)
            frame_nums = merged_in_frame.get(repo)
            if frame_nums:
                timeline_ctx[repo] = await timelines_for(repo, frame_nums)
    for repo, snapshot in controller_deploy_snapshot(controller_status).items():
        deploy_ctx.setdefault(repo, snapshot)
    return deploy_ctx, timeline_ctx


# Workflow-impact state (SPEC §4) — lazy module singletons. The resolver wraps
# gh subprocess fetches; the HistoryStore is the read-only pipeline_history.db
# at the operational default path (same file the daemon's poller opens — the
# edge reads it directly, like timelines_for reads the app DB, so no new
# orchestrator RPC is needed).
_impact_resolver = None
_history_store = None
_history_store_attempted = False


def _history_ci_graph(repo: str) -> dict | None:
    """ciGraph meta (``{prefixes, workflowName}``) for a repo, or None.

    Opens the store once per process; an absent/unreadable db file stays None
    (workflow impact then degrades to the honest null for every PR).
    """
    global _history_store, _history_store_attempted
    if not _history_store_attempted:
        _history_store_attempted = True
        try:
            from server.pipeline.history import HistoryStore
            from server.pipeline.history_migrate import default_dest
            _history_store = HistoryStore(default_dest())
        except Exception:
            _history_store = None
    if _history_store is None:
        return None
    try:
        return _history_store.ci_graph(repo)
    except Exception:
        return None


def _get_impact_resolver():
    global _impact_resolver
    if _impact_resolver is None:
        from server.pipeline.workflow_impact import GhBlobs, WorkflowImpactResolver
        _impact_resolver = WorkflowImpactResolver(GhBlobs(), _history_ci_graph)
    return _impact_resolver


async def _queue_cleared_ctx(prs_by_repo: dict[str, list]) -> dict[str, set[int]]:
    """Per repo, the queued PRs PR Doctor cleared of a failed merge group (#3617).

    PR Doctor's attribution names the culprit; every other PR in the failed group
    is innocent and must not read "Queue group failed". Read only for repos that
    have such a PR, so frames without a failed group never touch the DB.
    Fail-open: an unreadable row leaves the board as it was."""
    from server.automations.pr_doctor_queue import row_key
    from server.pipeline.dashboard_state import group_failed
    repos = [repo for repo, plist in prs_by_repo.items()
             if any(p.pr.in_merge_queue and group_failed(p.pr) for p in plist)]
    if not repos:
        return {}
    try:
        from sqlalchemy import select

        from server.db import db_session
        from server.db.models import AutomationTargetState
        async with db_session() as db:
            rows = (await db.execute(select(AutomationTargetState).where(
                AutomationTargetState.automation_id == "cicd-doctor",
                AutomationTargetState.target.in_([row_key(r) for r in repos])))).scalars().all()
    except Exception:
        log.debug("pipeline.queue_cleared_read_failed", exc_info=True)
        return {}
    by_key = {row.target: row.state or {} for row in rows}
    return {r: {int(n) for n in (by_key.get(row_key(r)) or {}).get("innocent") or []}
            for r in repos}


async def _workflow_impact_ctx(
    prs_by_repo: dict[str, list]
) -> dict[str, dict[int, dict]]:
    """Per-repo workflowImpact cards, computed once per frame (SPEC §4).

    Candidates: open PRs flagged ``touches_workflows`` with a known head sha.
    The resolver caches per (repo, head_sha) and is pruned to the live candidate
    set each frame (plotroom poller.ts:906-911). With no candidates the resolver
    is never constructed — hermetic route tests stay free of gh and sqlite.
    """
    candidates: list[tuple[str, int, str]] = []
    for repo, plist in prs_by_repo.items():
        for p in plist:
            pr = p.pr
            if pr.merged or pr.state == "merged":
                continue
            if pr.touches_workflows and pr.head_sha:
                candidates.append((repo, pr.number, pr.head_sha))
    if not candidates:
        if _impact_resolver is not None:      # evict leftovers from prior frames
            _impact_resolver.prune(set())
        return {}
    resolver = _get_impact_resolver()
    ctx: dict[str, dict[int, dict]] = {}
    for repo, number, head_sha in candidates:
        impact = await resolver.impact_for_async(repo, head_sha)
        if impact is not None:
            ctx.setdefault(repo, {})[number] = impact
    resolver.prune({(repo, sha) for repo, _, sha in candidates})
    return ctx


async def _sim_ctx(repos: list[str]) -> dict[str, dict]:
    """Per-repo mergeEtaSim inputs, gathered once per frame (SPEC §1).

    One set of store reads per repo (last-20 durations + 7-day run/eject counts
    → ejectProb), NOT per PR. ``since_iso`` is trailing-Z form to match
    group_history's stored ISO form (lexicographic ISO windowing).
    """
    now = datetime.now(timezone.utc)
    week_ago = now - timedelta(days=7)
    since_iso = week_ago.isoformat().replace("+00:00", "Z")
    ctx: dict[str, dict] = {}
    for repo in repos:
        samples = await group_run_samples(repo)
        if not samples:
            continue  # simulate_merge_eta would return None anyway; skip the reads
        runs = await count_group_runs(repo, since_iso)
        ejects = await count_group_ejects(repo, since_iso)
        # Measured enqueue→merge waits (#3196): the analytic p90 assumes every
        # group passes; this history is what the queue actually delivered.
        waits = [
            round(_iso_seconds(r.merged_at) - _iso_seconds(r.enqueued_at))
            for r in await tracked_merged(repo)
            if r.merged_at and r.enqueued_at
        ]
        ctx[repo] = {
            "duration_samples": samples,
            "eject_prob": eject_probability(runs, ejects),
            "history_p90": history_wait_p90(waits),
            "now_epoch": int(now.timestamp()),
        }
    return ctx


@repos_router.get("/snapshot")
async def pipeline_snapshot(
    request: Request,
    _identity: str = Depends(current_identity),
) -> dict:
    """One-shot warm frame for fast first paint (issue: background population).

    Returns the shared poller's latest cached frame — the same object the SSE
    feed streams — so a freshly loaded tab renders in a single round-trip
    instead of waiting for the stream's first frame. Cold start (poller present
    but no frame yet, or poller absent) falls back to a single inline build.
    """
    poller = getattr(request.app.state, "pipeline_state", None)
    if poller is not None:
        state = poller.snapshot()
        if state is None:
            state = await poller.build_now()
    else:
        state = await _build_state(request.app.state.sessions,
                                   deploy_status_fn=deploy_status_fn_for(request.app))
    return project_for_display(state) if is_display(request) else state


@repos_router.get("/events")
async def pipeline_events(
    request: Request,
    _identity: str = Depends(current_identity),
) -> StreamingResponse:
    orch = request.app.state.sessions
    poller = getattr(request.app.state, "pipeline_state", None)
    notifier = TransitionNotifier()

    display = is_display(request)

    def _frame(state: dict) -> str:
        # Full-state frame plus any transition notifications for this connection.
        # A display connection gets both minimized (#1408): the notification events
        # name the same PRs and sessions the frame does.
        out = f"data: {json.dumps(project_for_display(state) if display else state)}\n\n"
        for ev in notifier.diff(state):
            out += (f"event: notification\ndata: "
                    f"{json.dumps(project_for_display(ev) if display else ev)}\n\n")
        return out

    async def gen_cached():
        # Shared-poller path: the expensive build runs once in the background;
        # every connection reads the cache. Serve the warm frame immediately for
        # fast first paint (building one inline only on a truly cold cache).
        state = poller.snapshot()
        gen_seen = poller.generation
        if state is None:
            try:
                state = await poller.build_now()
                gen_seen = poller.generation
            except Exception:
                log.exception("pipeline SSE initial frame build failed")
        if state is not None:
            yield _frame(state)
        while True:
            if await request.is_disconnected():
                return
            # Blocks until a newer frame is published, or heartbeats on timeout.
            state, gen_seen = await poller.wait_for_frame(gen_seen, _EVENTS_INTERVAL_S)
            if state is not None:
                yield _frame(state)

    async def gen_inline():
        # Degraded path — no shared poller (e.g. lifespan not started). Rebuild
        # per cycle exactly as before, so the feed still works standalone.
        while True:
            if await request.is_disconnected():
                return
            try:
                state = await _build_state(
                    orch, deploy_status_fn=deploy_status_fn_for(request.app))
            except Exception:                 # carry-forward (b): one bad frame must
                log.exception("pipeline SSE frame build failed")  # not kill the feed
                await asyncio.sleep(_EVENTS_INTERVAL_S)
                continue
            yield _frame(state)
            await asyncio.sleep(_EVENTS_INTERVAL_S)

    body = gen_cached() if poller is not None else gen_inline()
    return StreamingResponse(
        body, media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class ReadyMergeBody(BaseModel):
    repo: str
    number: int


@repos_router.post("/pr/ready-merge")
async def ready_merge(
    body: ReadyMergeBody,
    request: Request,
    identity: str = Depends(current_identity),
) -> dict:
    """Plotroom PrRow parity: mark a draft PR ready + arm squash auto-merge. 409
    ``PR_HUMAN_HOLD`` / ``PR_HUMAN_HOLD_UNKNOWN`` for a held (or unverifiable) PR."""
    if not ci_issues.valid_repo(body.repo):
        raise HTTPException(status_code=422, detail="repo must be 'owner/name'")
    result = await request.app.state.sessions.ready_merge(body.repo, body.number)
    return await _audit_pr_mutation(request, identity, "pr.ready_merge", body.repo,
                                    body.number, result,
                                    ok=bool(result.get("autoMergeArmed")))


@repos_router.get("/insights/checks")
async def check_insights(
    request: Request,
    repo: str,
    window: str = "7d",
    _identity: str = Depends(current_identity),
) -> dict:
    orch = request.app.state.sessions
    result = orch.check_insights(repo, window)
    if inspect.isawaitable(result):
        result = await result
    return project_for_display(result) if is_display(request) else result


# --------------------------------------------------------------------------- #
# Deploy environment config (SPEC §3) — GET/PUT /api/pipeline/deploy-config     #
# --------------------------------------------------------------------------- #


class DeployEnv(BaseModel):
    name: str
    healthUrl: str
    auto: bool = False
    shaKey: str | None = None

    @field_validator("healthUrl")
    @classmethod
    def _http_url(cls, v: str) -> str:
        if not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError("healthUrl must start with http:// or https://")
        return v


class DeployConfigBody(BaseModel):
    repo: str
    environments: list[DeployEnv]
    enabled: bool = True


@repos_router.get("/deploy-config")
async def deploy_config_list(
    request: Request,
    _identity: str = Depends(current_identity),
) -> dict:
    orch = request.app.state.sessions
    result = orch.deploy_config_list()
    if inspect.isawaitable(result):
        result = await result
    return result


@repos_router.put("/deploy-config")
async def deploy_config_put(
    body: DeployConfigBody,
    request: Request,
    _identity: str = Depends(current_identity),
) -> dict:
    orch = request.app.state.sessions
    envs = [e.model_dump(exclude_none=True) for e in body.environments]
    result = orch.deploy_config_put(body.repo, envs, body.enabled)
    if inspect.isawaitable(result):
        await result
    return {"ok": True}
