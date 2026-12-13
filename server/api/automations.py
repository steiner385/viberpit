"""Automation registry API — list/read/configure code-defined automations."""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from server.audit import record_audit
from server.auth.middleware import current_identity
from server.automations.base import (
    AutomationStatus,
    operator_triggered,
    retired_config_keys_of,
    retired_modes_of,
    validate_config,
    work_class_of,
)
from server.automations.context import AutomationContext
from server.automations.engine_policy import policy_for
from server.automations.jobs import (
    LADDERS,
    EngineChange,
    EngineRow,
    Job,
    job_states,
    plan_job,
    plan_recommended,
    policy_caveats,
)
from server.automations.product_policy import load_policies
from server.automations.registry import registry
from server.automations.schedule import PRESETS, ScheduleError, next_runs, parse_schedule
from server.db import get_db
from server.db.models import (
    INACTIVE_SESSION_STATUSES,
    Automation as AutomationRow,
    AutomationEvent,
    Project,
    Session as DbSession,
    WorkItem,
)
from server.github.repo_canon import canonical_slugs, canonicalize_repo_list
from server.pm.holds import (
    DecisionHoldError,
    HoldPermissionError,
    actor_for_request,
    release_via_api,
)
from server.pm.dispatch_trust import (
    bundled_gated_refs, gated_platforms, ignored_refs, untrusted_refs)
from server.pm.refs import split_ref
from server.sessions.global_cap import read_global_cap
from server.config import get_settings
from server.time_iso import iso_utc

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/automations", tags=["automations"])


class PatchBody(BaseModel):
    enabled: bool | None = None
    mode: str | None = None
    config: dict | None = None
    # Optional cadence (#603). Pass {} to clear the schedule, omit to leave it.
    schedule: dict | None = None
    # Optimistic concurrency for `config` (the assistant's update_automation_config):
    # the values the caller last read for the keys it is changing. A key whose live
    # (default-filled) value differs refuses the whole write with 409.
    expected: dict | None = None


class TriggerBody(BaseModel):
    item_id: str
    kind: str


class ConsolidateBody(BaseModel):
    repo: str
    numbers: list[int]


class DispatchBody(BaseModel):
    refs: list[str]


async def _row(db, automation_id: str) -> AutomationRow:
    row = (await db.execute(
        select(AutomationRow).where(AutomationRow.id == automation_id))).scalar_one_or_none()
    if row is None:
        row = AutomationRow(id=automation_id, enabled=False)
        db.add(row)
        await db.flush()
    return row


def _automation_or_404(automation_id: str):
    try:
        return registry.get(automation_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="unknown automation")


async def _overview(request: Request) -> dict:
    """The orchestrator's live overview; empty (counts unknown) when it is unreachable."""
    orch = getattr(request.app.state, "sessions", None)
    if orch is None:
        return {}
    try:
        return await orch.automation_overview() or {}
    except Exception:
        return {}


def _park_rule(a, row, actionable_count):
    """``(switched_off, paused, actionable, parked)`` for one engine.

    A paused automation's decisions are PARKED, not waiting on the operator: they
    stay listed and actionable on its own page, but do not badge Delivery
    (#2936 — a disabled Session Feedback was 50 of 52). The one place this rule
    lives: the automations list and the jobs list both read it.
    """
    switched_off = not row.enabled or row.mode == "off"
    # An origin with no control loop has nothing to pause.
    paused = switched_off and not operator_triggered(a)
    parked_count = None if actionable_count is None else 0
    if paused and actionable_count is not None:
        actionable_count, parked_count = 0, actionable_count
    return switched_off, paused, actionable_count, parked_count


@router.get("")
async def list_automations(request: Request, _identity: str = Depends(current_identity),
                           db=Depends(get_db)) -> list[dict]:
    # Count live (non-ended/-archived) spawned sessions per automation in one grouped
    # query, so the list can show "N active" without a follow-up call per card.
    active_counts = dict((await db.execute(
        select(DbSession.origin, func.count())
        .where(DbSession.origin.is_not(None),
               DbSession.status.notin_(INACTIVE_SESSION_STATUSES))
        .group_by(DbSession.origin))).all())
    # Live badge status is rendered by the orchestrator (only it can reach the
    # in-process ctx where each loop stashes its counts). Best-effort: if the
    # orchestrator is unreachable, retain unknown rather than inventing idle.
    overview = await _overview(request)
    statuses = overview.get("statuses") or {}
    actionable_counts = overview.get("actionableCounts") or {}
    maintenance_counts = overview.get("maintenanceCounts") or {}
    out = []
    for a in registry.all():
        row = await _row(db, a.id)
        status = dict(statuses.get(a.id) or AutomationStatus(
            "Runtime telemetry unavailable", level="unknown").to_dict())
        active_sessions = int(active_counts.get(a.id, 0))
        actionable_count = actionable_counts.get(a.id)
        switched_off, paused, actionable_count, parked_count = _park_rule(
            a, row, actionable_count)
        # A previous scheduling/capacity wait no longer constrains a disabled
        # loop. Disabling never resolves an observed human decision, even when
        # its producer has no action provider or live session (e.g. a proposal).
        if switched_off and status.get("waitingReason") != "human":
            status.pop("waitingReason", None)
        oversight = registry.oversight_for(a.id)
        out.append({
            "id": a.id, "name": a.name, "description": a.description,
            "enabled": row.enabled,
            "mode": retired_modes_of(a).get(row.mode, row.mode) if row.mode else row.mode,
            "modes": list(a.modes),
            # Phase 3 (spec §9/§10): the runner's per-product rows ride INSIDE
            # ``status`` (``AutomationStatus.to_dict``) — a list for an automation
            # whose status carries per-product data, ``None`` for one that has no
            # concept of products (e.g. PR Doctor). Published once, so the browser
            # cannot read a stale sibling copy of the same fact (R3-8).
            "status": status,
            # Decisions only (``ActionableItem.kind``): what a human must decide.
            # Housekeeping the automation already settled rides separately so a
            # row can say "7 actionable · 47 maintenance" without the 47
            # lighting the badge.
            "actionableCount": actionable_count,
            "parkedCount": parked_count,
            # Published so the browser never re-derives the enabled/off rule.
            "paused": paused,
            "maintenanceCount": maintenance_counts.get(a.id),
            "oversight": oversight.to_dict() if oversight is not None else None,
            # The schema INCLUDING the engine fields this origin's audited
            # ceiling admits (none for a claude_only origin). Same source the
            # PATCH validates against, so the browser can never render a control
            # the server would reject.
            "configSchema": [f.to_dict() for f in registry.schema_for(a.id)],
            "enginePolicy": policy_for(a).value,
            # No control loop: the card renders its config (an engine ceiling
            # still applies) but no enable toggle, because there is nothing to
            # enable. Published rather than re-derived in the browser so the
            # rule lives only in ``automations.base.operator_triggered``.
            "operatorTriggered": operator_triggered(a),
            # "development" | "maintenance": whether this origin's sessions are
            # new work or housekeeping the sessions list keeps in the background.
            "workClass": work_class_of(a),
            "config": row.config or {},
            "schedule": row.schedule or None,
            "lastActiveAt": row.last_active_at.isoformat() if row.last_active_at else None,
            "activeSessions": active_sessions,
        })
    return out


class SchedulePreviewBody(BaseModel):
    schedule: dict


@router.post("/schedule/preview")
async def schedule_preview(body: SchedulePreviewBody,
                           _identity: str = Depends(current_identity)) -> dict:
    """Validate a candidate schedule and return its next fire times so the editor
    can show a live "next 3 runs" preview. 422 on a malformed schedule/cron."""
    from datetime import datetime
    try:
        parse_schedule(body.schedule)
    except ScheduleError as e:
        raise HTTPException(status_code=422, detail=str(e))
    runs = next_runs(body.schedule, datetime.now(), count=3)
    return {"nextRuns": [r.isoformat() for r in runs], "presets": PRESETS}


# --- Job dials (spec 2026-12-11 §5.2). Declared before every /{automation_id} route. ---

class JobLevelBody(BaseModel):
    level: str
    dry_run: bool = Field(False, alias="dryRun")


class RecommendedBody(BaseModel):
    dry_run: bool = Field(False, alias="dryRun")


async def _engine_rows(db) -> dict[str, EngineRow]:
    rows = (await db.execute(select(AutomationRow))).scalars().all()
    return {r.id: EngineRow(r.id, bool(r.enabled), r.mode) for r in rows}


async def _last_action(db, engine_ids: list[str]) -> dict | None:
    """The newest info/warn event across *engine_ids* — what the job last did."""
    if not engine_ids:
        return None
    event = (await db.execute(
        select(AutomationEvent)
        .where(AutomationEvent.automation_id.in_(engine_ids),
               AutomationEvent.level.in_(("info", "warn")))
        .order_by(AutomationEvent.ts.desc()).limit(1))).scalar_one_or_none()
    if event is None:
        return None
    return {"text": event.summary, "at": iso_utc(event.ts),
            "automationId": event.automation_id}


def _needs_you(rows: dict[str, EngineRow], engine_ids: list[str], counts: dict) -> int | None:
    """Sum of the engines' actionable counts (paused engines park theirs); ``None``
    when no engine's count is known. A missing row is what ``ensure_rows`` creates:
    disabled."""
    known = [_park_rule(registry.get(i), rows.get(i) or EngineRow(i, False, None),
                        counts.get(i))[2]
             for i in engine_ids]
    known = [n for n in known if n is not None]
    return sum(known) if known else None


async def _product_policies(db) -> tuple[list[dict], int]:
    """``(live products' effective policies, products dispatching automatically)`` —
    the two product facts the jobs list states, read once per request."""
    policies = await load_policies(db)
    live = set((await db.execute(
        select(Project.slug).where(Project.onboarding_state == "live"))).scalars().all())
    # Only live products dispatch: a stored ``auto`` on a product still onboarding
    # does nothing, so it must not make "issues get picked up" true.
    on = [p for slug, p in policies.items() if slug in live]
    return on, sum(1 for p in on if p.get("dispatch") == "auto")


@router.get("/jobs")
async def list_jobs(request: Request, _identity: str = Depends(current_identity),
                    db=Depends(get_db)) -> list[dict]:
    counts = (await _overview(request)).get("actionableCounts") or {}
    rows = await _engine_rows(db)
    live_policies, auto_dispatch = await _product_policies(db)
    # The same kill switch the synthesizer acts under (``effective_tolerance``).
    caveats = policy_caveats(rows, live_policies,
                             autoresolve_enabled=bool(get_settings().gate_autoresolve_enabled))
    out = []
    for state in job_states(rows):
        out.append({
            "id": state.job.id, "label": state.job.label, "promise": state.job.promise,
            "rung": state.rung.label,
            "available": [r.label for r in state.available],
            "custom": state.custom,
            "heldBack": state.held_back + caveats.get(state.job, []),
            "engines": [{
                "id": e.id, "name": e.name, "mode": e.mode, "rung": e.rung.label,
                "recommendedMode": e.recommended_mode,
                "recommendedRung": e.recommended_rung.label,
                "custom": e.custom,
                # Ladder order (== the engine's ``modes`` order), not rung order.
                "rungs": {m: r.label for m, r in LADDERS[e.id].rungs.items()},
            } for e in state.engines],
            "lastAction": await _last_action(db, [e.id for e in state.engines]),
            "needsYou": _needs_you(rows, [e.id for e in state.engines], counts),
            # Keep work moving only (``None`` elsewhere): how many products the
            # runner dispatches for without asking, so "issues get picked up" is
            # said only when some product would be picked up.
            "autoDispatchProducts":
                auto_dispatch if state.job is Job.KEEP_WORK_MOVING else None,
        })
    return out


async def _apply_changes(db, changes: list[EngineChange], *, job: str, level: str | None,
                         dry_run: bool, identity: str) -> dict:
    failures = []
    # A no-op action (every engine already there) writes nothing and audits nothing.
    if not dry_run and changes:
        for change in changes:
            automation = registry.get(change.id)
            error = await apply_engine_state(
                db, automation, await _row(db, change.id), enabled=change.after_enabled,
                mode=change.after_mode, identity=identity, audit=False)
            if error is not None:
                failures.append({"id": change.id, "error": error})
        await record_audit(db=db, type="automation.job.set", identity=identity, detail={
            "job": job, "level": level,
            "changes": [{"id": c.id, "before": c.before_mode, "after": c.after_mode,
                         "enabled": c.after_enabled} for c in changes]})
    return {"changes": [{"id": c.id, "before": c.before_mode, "after": c.after_mode}
                        for c in changes],
            "failures": failures}


@router.post("/jobs/recommended")
async def apply_recommended(body: RecommendedBody, _identity: str = Depends(current_identity),
                            db=Depends(get_db)) -> dict:
    changes = plan_recommended(await _engine_rows(db))
    return await _apply_changes(db, changes, job="recommended", level=None,
                                dry_run=body.dry_run, identity=_identity)


@router.post("/jobs/{job_id}")
async def set_job_level(job_id: str, body: JobLevelBody,
                        _identity: str = Depends(current_identity), db=Depends(get_db)) -> dict:
    job = next((j for j in Job if j.id == job_id), None)
    if job is None:
        raise HTTPException(status_code=404, detail="unknown job")
    rows = await _engine_rows(db)
    state = next(s for s in job_states(rows) if s.job is job)
    target = next((r for r in state.available if r.label == body.level), None)
    if target is None:
        raise HTTPException(
            status_code=422,
            detail=f"{job.label} offers {', '.join(r.label for r in state.available)}, "
                   f"not {body.level!r}")
    return await _apply_changes(db, plan_job(job, target, rows), job=job.id, level=target.label,
                                dry_run=body.dry_run, identity=_identity)


@router.get("/{automation_id}/events")
async def list_events(automation_id: str, limit: int = 100, target: str | None = None,
                      kind: str | None = None,
                      _identity: str = Depends(current_identity)) -> list[dict]:
    _automation_or_404(automation_id)
    ctx = AutomationContext(automation_id)
    return await ctx.list_events(limit=limit, target=target, kind=kind)


@router.get("/{automation_id}/sessions")
async def spawned_sessions(automation_id: str, _identity: str = Depends(current_identity),
                           db=Depends(get_db)) -> list[dict]:
    _automation_or_404(automation_id)
    rows = (await db.execute(
        select(DbSession).where(DbSession.origin == automation_id)
        .order_by(DbSession.created_at.desc()).limit(50))).scalars().all()
    return [{"id": s.id, "name": s.name, "status": s.status, "originRef": s.origin_ref}
            for s in rows]


async def _canonicalize_enabled_repos(config: dict | None) -> dict | None:
    """*config* with ``enabled_repos`` rewritten to GitHub's canonical names.

    The write path is where a rename alias has to be stopped. GitHub forwards a
    renamed repository forever, so a slug entered (or stored) before a rename
    keeps resolving — it just becomes a SECOND string key for one repo, and
    pr-doctor keys its jobs on ``"owner/repo#N"``. Two keys meant two concurrent
    sessions on the same pull request, on the same branch.

    Fails open: :func:`canonicalize_repo_list` returns the list untouched when the
    lookup cannot be made, so an operator's save is never blocked by a GitHub blip.
    """
    repos = (config or {}).get("enabled_repos")
    if not isinstance(repos, list) or not repos:
        return config
    # ``_run_gh`` is a blocking subprocess; keep it off the event loop.
    canonical = await asyncio.to_thread(canonicalize_repo_list, repos)
    if canonical != repos:
        log.info("automations.enabled_repos.canonicalized %s -> %s", repos, canonical)
    return {**(config or {}), "enabled_repos": canonical}


def _config_expectation_mismatches(schema, stored: dict, expected: dict) -> list[str]:
    """One line per `expected` key whose live value is not what the caller read.
    "Live" is the stored value, else the schema default — what the card shows."""
    fields = {f.key: f for f in schema}
    out = []
    for key, want in expected.items():
        if key not in fields:
            out.append(f"{key}: not a config key of this automation")
            continue
        live = stored[key] if key in stored else fields[key].default
        if live != want:
            out.append(f"{key} is {live!r}, not {want!r}")
    return out


async def _unresolvable_new_repos(config: dict, stored: dict) -> list[str]:
    """Repos newly added to `enabled_repos` that GitHub cannot resolve.

    Only a refusal when the lookup itself worked (some repo resolved): an
    unreachable GitHub answers `{}`, and a config write must not fail on a blip."""
    new = [r for r in config.get("enabled_repos") or []
           if r not in (stored.get("enabled_repos") or [])]
    if not new:
        return []
    resolved = await asyncio.to_thread(canonical_slugs, new)
    return [r for r in new if r not in resolved] if resolved else []


@router.patch("/{automation_id}")
async def patch_automation(automation_id: str, body: PatchBody,
                           _identity: str = Depends(current_identity), db=Depends(get_db)) -> dict:
    automation = _automation_or_404(automation_id)
    row = await _row(db, automation_id)
    if operator_triggered(automation) and (body.enabled is not None
                                           or body.mode is not None
                                           or body.schedule):
        # An origin with no control loop has nothing to enable, run in a mode, or
        # schedule; accepting the write would persist a state no reader consults
        # and show the operator a switch that does not switch anything. Its
        # config (including the engine ceiling's fields) is still patchable.
        raise HTTPException(
            status_code=422,
            detail=f"{automation_id} has no control loop: it spawns only when "
                   "triggered, so it cannot be enabled, moded or scheduled")
    if body.mode is not None and body.mode not in automation.modes:
        raise HTTPException(status_code=422, detail=f"invalid mode {body.mode!r}")
    if body.expected is not None:
        if body.config is None:
            raise HTTPException(status_code=422, detail="expected only applies to a config change")
        mismatches = _config_expectation_mismatches(
            registry.schema_for(automation_id), row.config or {}, body.expected)
        if mismatches:
            raise HTTPException(status_code=409, detail={
                "error": "config_expectation_mismatch",
                "message": "The config changed since it was read: " + "; ".join(mismatches)
                           + ". Re-read it and ask again."})
    config = None
    if body.config is not None:
        # A partial body is a MERGE over the stored row (spec 2026-09-20 §7): the
        # Capacity page's push-level radio and runner form each send only the keys
        # they own, and validate_config fills any absent key with its default —
        # so validating the bare body would silently reset every sibling key.
        schema = registry.schema_for(automation_id)
        retired = retired_config_keys_of(automation)
        known = {f.key for f in schema} | set(retired)
        # Only keys the schema (or its retired list) knows come along from the
        # stored row: a stale key on an old row (e.g. a narrowed schema) must
        # not make every partial PATCH 422 until someone edits the database.
        merged = {**{k: v for k, v in (row.config or {}).items() if k in known}, **body.config}
        try:
            # Validated against the ENGINE-AWARE schema: an origin with no Codex
            # acceptance evidence offers no `engine` field, so `{"engine": ...}`
            # lands here as an unknown key and 422s. That is the enforcement —
            # not a special case downstream (Phase 7, Task 7.1). Keys the origin
            # RETIRED are dropped instead of 422'd, so a client echoing back the
            # config it was served before a field was removed still saves.
            validated = validate_config(schema, merged, retired=retired)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
        if automation_id == "backlog-runner" and "max_concurrent" in body.config:
            # spec 2026-09-20 §6: the runner ceiling is a share of the global cap.
            cap = (await read_global_cap(db)).effective
            if validated["max_concurrent"] > cap:
                raise HTTPException(
                    status_code=422,
                    detail=f"Runner ceiling {validated['max_concurrent']} exceeds the effective global cap ({cap})")
        if body.expected is not None:
            missing = await _unresolvable_new_repos(validated, row.config or {})
            if missing:
                raise HTTPException(status_code=422, detail={
                    "error": "unknown_repo",
                    "message": f"GitHub cannot find: {', '.join(missing)}"})
        config = await _canonicalize_enabled_repos(validated)
    if body.schedule is not None:
        try:
            parse_schedule(body.schedule)  # validate; reject a bad cron/window
        except ScheduleError as e:
            raise HTTPException(status_code=422, detail=str(e))
        row.schedule = body.schedule or None
    await apply_engine_state(db, automation, row, enabled=body.enabled, mode=body.mode,
                             config=config, identity=_identity)
    return {"id": automation_id, "enabled": row.enabled, "mode": row.mode,
            "config": row.config or {}}


async def apply_engine_state(db, automation, row: AutomationRow, *, enabled: bool | None,
                             mode: str | None, identity: str, audit: bool = True,
                             config: dict | None = None) -> str | None:
    """THE write path for an engine's mode/enabled (and validated config): the PATCH
    and every job-dial write go through it, so they cannot drift.

    Assigns whatever is not ``None``, records ``automation.config`` when config or
    mode changed (``audit=False`` for a job action, which records its own single
    ``automation.job.set`` row), flushes, then lets the engine react. A failing
    ``on_state_change`` is best-effort — it surfaces as an error event, not a 500 —
    and its message is returned so a multi-engine caller can report it.
    """
    before_config, before_mode = dict(row.config or {}), row.mode
    if mode is not None:
        row.mode = mode
    if config is not None:
        row.config = config
    if enabled is not None:
        row.enabled = enabled
    if audit and (row.config != before_config or row.mode != before_mode):
        await record_audit(db=db, type="automation.config", identity=identity, detail={
            "id": automation.id,
            "config": {k: {"before": before_config.get(k), "after": (row.config or {}).get(k)}
                       for k in sorted(set(before_config) | set(row.config or {}))
                       if before_config.get(k) != (row.config or {}).get(k)},
            "mode": {"before": before_mode, "after": row.mode}
            if row.mode != before_mode else None})
    await db.flush()
    ctx = AutomationContext(automation.id)
    try:
        await automation.on_state_change(enabled=row.enabled, mode=row.mode,
                                         config=row.config or {}, ctx=ctx)
    except Exception as e:
        # ``emit`` writes through its own session; on SQLite it would wait out the
        # busy timeout behind this request's flushed, uncommitted row writes. The
        # state change is kept whatever the engine's reaction did (it is
        # best-effort), so commit it first and the event lands at once.
        await db.commit()
        await ctx.emit("error", "on_state_change failed", kind="error")
        return str(e) or type(e).__name__
    return None


@router.get("/cicd-doctor/findings")
async def cicd_doctor_findings(status: str = "open", repo: str | None = None,
                               _identity: str = Depends(current_identity),
                               db=Depends(get_db)) -> list[dict]:
    """CI/CD Doctor findings, newest first. Reads the DB directly — the loop's
    state is all persisted, so no orchestrator round-trip is needed."""
    from server.db.models import CiFinding
    _automation_or_404("cicd-doctor")
    stmt = select(CiFinding).order_by(CiFinding.last_seen_at.desc()).limit(200)
    if status != "all":
        stmt = stmt.where(CiFinding.status == status)
    if repo is not None:
        stmt = stmt.where(CiFinding.repo == repo)
    rows = (await db.execute(stmt)).scalars().all()
    return [{"id": f.id, "repo": f.repo, "kind": f.kind, "title": f.title,
             "status": f.status, "detail": f.detail or {},
             "issueNumber": f.issue_number,
             "firstSeenAt": f.first_seen_at.isoformat() if f.first_seen_at else None,
             "lastSeenAt": f.last_seen_at.isoformat() if f.last_seen_at else None}
            for f in rows]


@router.get("/backlog-runner/groups")
async def backlog_runner_groups(_identity: str = Depends(current_identity),
                                db=Depends(get_db)) -> dict:
    """The current backlog grouping plan, priority order. Reads the DB directly
    — the background optimizer persists every generation, so no orchestrator
    round-trip is needed. Read-only: the runner consumes groups on its own."""
    from server.automations.backlog_grouping import group_view
    from server.db.models import BacklogGroup
    _automation_or_404("backlog-runner")
    rows = (await db.execute(
        select(BacklogGroup).order_by(BacklogGroup.rank))).scalars().all()
    return {
        "generation": rows[0].generation if rows else None,
        "createdAt": rows[0].created_at if rows else None,
        # Generation-level: the parser fell back to all singletons (#2217).
        "degraded": bool(rows[0].degraded) if rows else False,
        "groups": [group_view(r) for r in rows],
    }


@router.get("/{automation_id}/actionable")
async def list_automation_actionable(automation_id: str, request: Request,
                                     _identity: str = Depends(current_identity)) -> list[dict]:
    """Detected items an automation can act on now, for the card's action buttons."""
    _automation_or_404(automation_id)
    orch = request.app.state.sessions
    return await orch.automation_actionable(automation_id)


@router.post("/{automation_id}/trigger")
async def trigger_automation_action(automation_id: str, body: TriggerBody, request: Request,
                                    _identity: str = Depends(current_identity)) -> dict:
    """Fire one manual action on an actionable item; returns the TriggerResult."""
    _automation_or_404(automation_id)
    orch = request.app.state.sessions
    from server.pm.holds import actor_for_request
    # The verified actor (a person's login, or ``assistant:<login>`` for the drawer) is
    # what a provider that acts AS the caller (decision-escalation) gates on; the rest ignore it.
    result = await orch.automation_trigger(automation_id, body.item_id, body.kind,
                                           identity=actor_for_request(request))
    if result.get("status") == "no_provider":
        raise HTTPException(status_code=404, detail=result.get("message", "no action provider"))
    if result.get("status") == "invalid_kind":
        raise HTTPException(status_code=422, detail=result.get("message", "invalid kind"))
    return result


# -- the clustered inbox (#2936) ------------------------------------------------
# One generic seam (orch.automation_inbox) under six routes. Today only Session
# Feedback offers an inbox; any other automation 404s like a missing provider.

class ClusterIdsBody(BaseModel):
    ids: list[str]


class FileClusterBody(ClusterIdsBody):
    title: str
    body: str


class DismissClusterBody(ClusterIdsBody):
    fixedBy: int | None = None


class AttachClusterBody(ClusterIdsBody):
    issue: int | None = None
    sessionId: str | None = None


_INBOX_422 = frozenset({"invalid_ids", "invalid_op", "invalid_params"})


async def _inbox(request: Request, automation_id: str, op: str, params: dict) -> dict:
    _automation_or_404(automation_id)
    from server.pm.holds import actor_for_request
    result = await request.app.state.sessions.automation_inbox(
        automation_id, op, params, identity=actor_for_request(request))
    if result.get("status") == "no_provider":
        raise HTTPException(status_code=404, detail=result.get("message", "no inbox"))
    if result.get("status") in _INBOX_422:
        raise HTTPException(status_code=422, detail=result.get("message", "invalid request"))
    return result


@router.get("/{automation_id}/clusters")
async def list_inbox_clusters(automation_id: str, request: Request,
                              _identity: str = Depends(current_identity)) -> dict:
    """The automation's inbox grouped into clusters: ``{clusters, llm, total, digest}``
    — each cluster with its ``possiblyFixed`` PRs, ``digest`` the aged-out reports."""
    return await _inbox(request, automation_id, "clusters", {})


@router.post("/{automation_id}/clusters/restore")
async def restore_inbox_reports(automation_id: str, body: ClusterIdsBody, request: Request,
                                _identity: str = Depends(current_identity)) -> dict:
    """Bring the aged-out reports *ids* back into the inbox."""
    return await _inbox(request, automation_id, "restore", {"ids": body.ids})


@router.post("/{automation_id}/clusters/draft")
async def draft_inbox_cluster(automation_id: str, body: ClusterIdsBody, request: Request,
                              _identity: str = Depends(current_identity)) -> dict:
    """A generated issue ``{title, body}`` for the reports *ids* — nothing is filed."""
    return await _inbox(request, automation_id, "draft", {"ids": body.ids})


@router.post("/{automation_id}/clusters/file")
async def file_inbox_cluster(automation_id: str, body: FileClusterBody, request: Request,
                             _identity: str = Depends(current_identity)) -> dict:
    """File ONE issue (operator-edited title/body) for the reports *ids*."""
    return await _inbox(request, automation_id, "file",
                        {"ids": body.ids, "title": body.title, "body": body.body})


@router.post("/{automation_id}/clusters/dismiss")
async def dismiss_inbox_cluster(automation_id: str, body: DismissClusterBody, request: Request,
                                _identity: str = Depends(current_identity)) -> dict:
    """Dismiss the reports *ids* — optionally as fixed by PR ``fixedBy``."""
    return await _inbox(request, automation_id, "dismiss",
                        {"ids": body.ids, "fixedBy": body.fixedBy})


@router.post("/{automation_id}/clusters/attach")
async def attach_inbox_cluster(automation_id: str, body: AttachClusterBody, request: Request,
                               identity: str = Depends(current_identity)) -> dict:
    """Attach the reports *ids* to an existing issue (one comment with their
    evidence) or a live session (sent to it as a prompt); either way they leave the
    inbox. Exactly one of ``issue`` / ``sessionId``.

    The session leg runs HERE, on the edge, not in the daemon op: only the edge's
    orchestrator routes to a session on any host, and it sends through the same
    path as ``POST /api/sessions/{id}/prompt``. The rows move only once the session
    took the prompt."""
    if (body.issue is None) == (body.sessionId is None):
        raise HTTPException(status_code=422, detail="give exactly one of issue or sessionId")
    if body.issue is not None:
        return await _inbox(request, automation_id, "attach_issue",
                            {"ids": body.ids, "issue": body.issue})
    session_id = str(body.sessionId)
    orch = request.app.state.sessions
    record = await orch.get_session(session_id)
    if record is None or getattr(record, "status", None) in INACTIVE_SESSION_STATUSES:
        raise HTTPException(status_code=409, detail="that session is not live — pick another")
    evidence = await _inbox(request, automation_id, "evidence", {"ids": body.ids})
    from server.api.sessions import resume_and_send_prompt
    from server.sessions.commands.catalog import APP_COMMAND, APP_COMMAND_REFUSED
    _, delivery = await resume_and_send_prompt(orch, session_id, str(evidence["text"]), identity)
    if delivery in (APP_COMMAND, APP_COMMAND_REFUSED):
        # The evidence text began with an app command (`/plan`, `/fast` …). Automation
        # is not a person, so send_prompt refuses it (D-16a S1) — and either way it was
        # not handed to the session as the reports.
        return {"status": "failed", "level": "error",
                "message": "The reports start with a slash command, which automation "
                           "does not run — nothing changed"}
    if delivery != "sent":
        return {"status": "failed", "level": "error",
                "message": f"The session did not take the reports ({delivery}) — nothing changed"}
    return await _inbox(request, automation_id, "mark_attached_session",
                        {"ids": body.ids, "sessionId": session_id})


@router.get("/pr-doctor/jobs/{job_id}")
async def pr_doctor_job_status(job_id: str, request: Request,
                               _identity: str = Depends(current_identity)) -> dict:
    """Live phase of an async pr-doctor trigger (issue #668). The trigger returns
    a job id immediately; the UI polls this to show cloning → assessing →
    spawning → ready and, on failure, which phase failed. 404 once the job is
    gone (evicted or lost to a daemon restart)."""
    _automation_or_404("pr-doctor")
    orch = request.app.state.sessions
    job = await orch.pr_doctor_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    return job


@router.get("/pr-doctor/consolidation")
async def pr_doctor_consolidation(request: Request,
                                  _identity: str = Depends(current_identity)) -> dict:
    """Open PRs (per repo) + suggested consolidation clusters for the picker."""
    _automation_or_404("pr-doctor")
    orch = request.app.state.sessions
    return await orch.consolidation_candidates()


@router.post("/pr-doctor/consolidate")
async def pr_doctor_consolidate(body: ConsolidateBody, request: Request,
                                _identity: str = Depends(current_identity)) -> dict:
    """Spawn one session to consolidate the selected PRs. Semantic rejections
    (<2 PRs, closed PR) come back as graceful TriggerResults, not 4xx — only a
    malformed body is a 422 (pydantic)."""
    _automation_or_404("pr-doctor")
    orch = request.app.state.sessions
    return await orch.automation_consolidate(body.repo, body.numbers)


@router.get("/backlog-runner/candidates")
async def backlog_runner_candidates(request: Request,
                                    _identity: str = Depends(current_identity)) -> dict:
    """The runner's current candidate pool (the ranked priority queue, unclaimed)
    for manual dispatch."""
    _automation_or_404("backlog-runner")
    orch = request.app.state.sessions
    candidates = await orch.backlog_candidates()
    return {"candidates": candidates}


@router.post("/backlog-runner/dispatch")
async def backlog_runner_dispatch(body: DispatchBody, request: Request,
                                  identity: str = Depends(current_identity),
                                  db=Depends(get_db)) -> dict:
    """Immediately claim + spawn a session for the given issue refs.

    Implement now from the roadmap dialog: before the spawn, release any
    owner_action hold on the target issue(s) in the same request (spec
    2026-09-18 §7, RELEASE_SIGNALS "implement"), through the same
    ``server/pm/holds.py:release_via_api`` sequence the Retry endpoint uses —
    ``only_kind="owner_action"`` so the kinds with no release path here
    (evidence / stronger_model, which exit on their own) are left untouched
    instead of failing the dispatch.

    The hold release is committed before the spawn, so an orchestrator failure
    afterwards leaves the hold released with no session. That is acceptable
    (spec decision 6): the item simply re-enters the queue at the product
    default, which is what Retry alone would have done."""
    _automation_or_404("backlog-runner")
    if not body.refs:
        raise HTTPException(status_code=400, detail="refs must be non-empty")
    # Fail-closed author trust: this path does not re-rank, so an untrusted (or
    # unmirrored) issue — e.g. one the assistant was steered to by injected text —
    # must be refused here, before any hold is released.
    refused = await untrusted_refs(db, body.refs)
    if refused:
        raise HTTPException(status_code=422, detail={
            "error": "untrusted_author",
            "message": f"{', '.join(refused)}: the issue is not mirrored or its author is "
                       "not trusted, so the runner will not dispatch it (add the author to "
                       "the product's trusted_authors to allow it)"})
    # #3111: the operator's "never dispatch this" label holds on this path too — it
    # skips the ranked pool, and the hold release below would commit with no spawn.
    ignored = await ignored_refs(db, body.refs)
    if ignored:
        raise HTTPException(status_code=422, detail={
            "error": "ignored",
            "message": f"{', '.join(ignored)}: labelled viberpit-ignore, so the runner "
                       "will not dispatch it (remove the label to allow it)"})
    # Host-platforms spec §3: an env-gated issue is dispatched alone — refused here,
    # like the two above, before any hold is released.
    bundled = bundled_gated_refs(await gated_platforms(db, body.refs))
    if bundled:
        raise HTTPException(status_code=422, detail={
            "error": "platform_singleton",
            "message": f"{', '.join(bundled)}: env-gated work is dispatched alone, "
                       "never bundled with other issues"})
    actor = actor_for_request(request)
    for ref in body.refs:
        parts = split_ref(ref)
        if parts is None:
            continue
        repo, number = parts
        wi = (await db.execute(select(WorkItem).where(
            WorkItem.repo == repo, WorkItem.number == number,
            WorkItem.kind == "issue"))).scalar_one_or_none()
        if wi is None:
            continue
        try:
            await release_via_api(db, wi, actor=actor, identity=identity,
                                  signal="implement", only_kind="owner_action")
        except DecisionHoldError as e:
            raise HTTPException(status_code=422, detail={
                "error": "bad_hold", "message": str(e)}) from e
        except HoldPermissionError as e:
            raise HTTPException(status_code=422, detail={
                "error": "hold_not_permitted", "message": str(e)}) from e
    # Commit (rather than leaving this to `get_db`'s post-route commit) BEFORE
    # calling into the orchestrator: it opens its own DB session to claim
    # ownership, and SQLite serializes writers — an open write transaction here
    # would "database is locked" against that claim.
    await db.commit()
    orch = request.app.state.sessions
    return await orch.backlog_runner_dispatch(body.refs)
