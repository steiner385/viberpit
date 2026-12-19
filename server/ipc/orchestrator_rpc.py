"""Expose a real SessionOrchestrator over the A1 daemon RPC/event transport.

Keeps orchestrator knowledge out of the generic transport (daemon.py). A2.1 wires
the vertical-slice methods; A2.2 adds the rest.
"""
import asyncio
import logging
from server.ipc.daemon import register_rpc
from server.obs.tasks import supervise
from server.sessions.types import SYSTEM_IDENTITY
from server.sessions.engine import AgentEngine, parse_agent_engine

log = logging.getLogger(__name__)


def register_orchestrator_rpc(app, orch) -> None:
    # session_id -> the driver object whose events() a live pump task is forwarding.
    # Must track the DRIVER, not just the session_id: a driver can be torn down and
    # rebuilt (watchdog/token recompose, resume after detach) while the session_id is
    # unchanged. A plain set that was added-to but never cleared stranded the pump on
    # the dead driver forever — the replacement driver's events published nowhere and
    # the live transcript froze until a reattach forced a disk replay. Keying on driver
    # identity lets ensure_driver restart the pump for a swapped-in driver — and lets the
    # orchestrator's on_driver_replaced hook (below) restart it for a RECOVERY swap
    # (rotation / 401 recompose / crash relaunch) that carries no RPC at all.
    app.state.pumped = {}
    # session_id -> (driver, consecutive-failure count). Keyed on driver identity so a
    # genuinely NEW driver object gets its own one-retry budget; the SAME driver failing
    # its restart trips the count to 2 → give up (bounded, no hot loop). See _on_pump_failed.
    app.state.pump_failures = {}
    # Lifetime consecutive-failure count for the single global pump.
    app.state.global_pump_failures = 0

    async def _global_pump():
        q = orch.subscribe_events()
        while True:
            ev = await q.get()
            await app.state.publish("_global", ev)

    def _on_global_pump_failed(exc: BaseException) -> None:
        # The global pump dying stops ALL lifecycle/status frames to every edge. Restart
        # ONCE; a second consecutive failure logs loudly and gives up (no hot loop).
        app.state.global_pump_failures += 1
        if app.state.global_pump_failures > 1:
            log.error("global pump failed %d× consecutively — giving up; lifecycle/status "
                      "frames to every edge have stopped", app.state.global_pump_failures)
            return
        log.warning("global pump failed — restarting once")
        _start_global_pump()

    def _start_global_pump() -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            app.state.global_pump = None   # no loop at register time (sync TestClient tests don't use the bus)
            return
        app.state.global_pump = supervise(
            loop.create_task(_global_pump(), name="global-pump"),
            name="global-pump", on_failure=_on_global_pump_failed)

    _start_global_pump()

    async def _pump(session_id: str, driver) -> None:
        try:
            async for e in driver.events():
                await app.state.publish(session_id, e.to_wire())
        finally:
            # Self-clean so a future ensure_driver (reattach, or a new driver after a
            # recompose) can restart the pump. Only clear if we're still the registered
            # pump for this driver — a newer pump may already have replaced us.
            if app.state.pumped.get(session_id) is driver:
                del app.state.pumped[session_id]

    def _on_pump_failed(session_id: str, driver, exc: BaseException) -> None:
        # A pump whose driver.events() raised froze this session's live transcript.
        # Restart it ONCE on the same driver (the finally above already cleared its
        # registration). Per-driver consecutive counting: a NEW driver object resets to
        # 1 (fresh budget) while the SAME driver's restart failing trips 2 → give up.
        prev_driver, count = app.state.pump_failures.get(session_id, (None, 0))
        count = count + 1 if prev_driver is driver else 1
        app.state.pump_failures[session_id] = (driver, count)
        if count > 1:
            log.error("pump for session %s failed %d× consecutively — giving up; its live "
                      "transcript is frozen until a reattach", session_id, count)
            return
        # Only restart if nothing newer took over: a recovery swap installs a replacement
        # driver + its own pump via on_driver_replaced, so restarting the dead driver would
        # clobber it (and _ensure_pump would happily overwrite pumped[session_id]).
        if app.state.pumped.get(session_id) is None:
            log.warning("pump for session %s failed — restarting once", session_id)
            _ensure_pump(session_id, driver)

    def _ensure_pump(session_id: str, driver) -> None:
        # (Re)start the pump whenever the live driver isn't the one we're already
        # pumping — first attach, OR a swapped-in driver after a teardown/recompose.
        # Same driver → no-op (avoids double-pumping, which would duplicate events).
        # Single source of truth: called by the ensure_driver RPC (attach), the
        # orchestrator's on_driver_replaced hook (recovery swap with no RPC), and the
        # supervised one-retry restart in _on_pump_failed.
        if app.state.pumped.get(session_id) is not driver:
            app.state.pumped[session_id] = driver
            supervise(
                asyncio.create_task(_pump(session_id, driver), name=f"pump-{session_id}"),
                name=f"pump-{session_id}",
                on_failure=lambda exc: _on_pump_failed(session_id, driver, exc))

    # A recovery path (orchestrator._reassign) swaps a session's driver WITHOUT any RPC,
    # so ensure_driver never runs to restart the pump: the old driver's events() ends,
    # its pump self-cleans, and no new pump starts — freezing every already-attached
    # viewer's live transcript until they reattach. The orchestrator notifies us on each
    # swap; restart the pump on the new driver. Loop-safe: the orchestrator drives the
    # swap on this same event loop, so create_task inside _ensure_pump has a running loop.
    orch.on_driver_replaced = _ensure_pump

    async def ensure_driver(params: dict) -> dict:
        session_id = params["session_id"]
        driver = await orch.ensure_driver(session_id, params.get("identity", SYSTEM_IDENTITY))
        if driver is None:
            return {"found": False}
        _ensure_pump(session_id, driver)
        return {"found": True, "status": driver.current_status(), "queued": driver.queued(),
                "permission_mode": getattr(driver, "mode", None),
                "head_seq": app.state.head_seq(session_id),
                "resume_since": app.state.resume_since(session_id),
                "turn_active": app.state.turn_open_for(session_id),
                # Epoch seconds of the open turn's start (None when no turn is open).
                # The edge hands it to replay_window so the incomplete-turn drop only
                # trims the turn that actually IS in progress (resume-lag bug: the
                # disk's last user entry can belong to a PREVIOUS, completed turn).
                "turn_started_at": app.state.turn_started_at(session_id)}

    async def ring_covers(params: dict) -> dict:
        # Wave-3 cursor catch-up coverage probe: can the daemon ring replay this stream
        # from `since` (the browser's contiguous srcSeq cursor) with no GAP? Pure read of
        # the ring state — the edge (RemoteOrchestrator.ring_covers) decides resumeOk vs
        # full replay off the boolean, BEFORE anything is enqueued.
        #
        # `epoch` rides the SAME response (#497 stale-epoch RPC race): the edge's epoch gate
        # compares the cursor's minting epoch against the epoch this daemon reports RIGHT NOW,
        # not against the edge's cached epoch — which can be stale-but-non-None while the
        # events-reader is still in reconnect backoff after a daemon restart. Reporting it here
        # makes the gate authoritative at gate time; the coverage semantics are unchanged.
        covered = app.state.ring_covers(params["session_id"], params.get("since"))
        return {"covered": bool(covered), "epoch": app.state.epoch}

    async def ring_tail(params: dict) -> dict:
        # One-shot ring snapshot after `since` for the cursor catch-up: the edge replays
        # these (then continues on the shared live fan-out, deduping by seq). See
        # daemon.ring_tail for why a snapshot RPC rather than a since-override subscribe.
        return app.state.ring_tail(params["session_id"], params.get("since"))

    async def list_sessions(params: dict) -> dict:
        # The param is only sent when True, so an older edge talking to a newer daemon
        # (and vice versa) keeps the default "assistants excluded" behaviour.
        kw = {"include_assistant": True} if params.get("include_assistant") else {}
        return {"sessions": [r.to_dict() for r in orch.list_sessions(**kw)]}

    async def get_session(params: dict) -> dict:
        rec = orch.get_session(params["session_id"])
        return {"session": rec.to_dict() if rec is not None else None}

    async def find_assistant(params: dict) -> dict:
        # The drawer's owner-scoped lookup. Deliberately NOT served off list_sessions on
        # the edge: that call excludes assistants by default, and the daemon-side
        # find_assistant also adopts an idle-reaped `ended` row back into _records
        # (_adopt_reaped_assistant, #1122) — a filter over the list would miss it and
        # mint a second thread over the first one's transcript.
        rec = await orch.find_assistant(owner_identity=params["owner_identity"])
        return {"session": rec.to_dict() if rec is not None else None}

    async def create_session(params: dict) -> dict:
        launch = dict(params)
        if "engine" in launch:
            engine = parse_agent_engine(launch["engine"])
        else:
            engine = parse_agent_engine(None, legacy_default=True)
        if engine is not AgentEngine.CLAUDE_CODE:
            launch["engine"] = engine
        else:
            # Missing/Claude stays byte-compatible with the protocol-v1 request.
            launch.pop("engine", None)
        rec = await orch.create_session(**launch)
        return {"session": rec.to_dict()}

    async def send_prompt(params: dict) -> dict:
        # `interrupt` (interrupt-and-post) and `context` (the assistant's route chip,
        # spec §4.5) are only forwarded when set, so an edge that predates either
        # keeps the plain queued-send contract — and an older edge's payload never
        # grows keys this orchestrator would reject. There is no `**params` splat to
        # lean on here: an unlisted key is silently dropped, which is how the chip
        # went missing on the deployed edge→daemon path.
        extra: dict[str, object] = {"interrupt": True} if params.get("interrupt") is True else {}
        if params.get("context") is not None:
            extra["context"] = params["context"]
        # The APP_ONLY gate (D-16a S1): who sent it. Absent = not a person = refused.
        for key in ("command_origin", "identity"):
            if isinstance(params.get(key), str):
                extra[key] = params[key]
        status = await orch.send_prompt(params["session_id"], params["text"],
                                        params.get("images"), **extra)
        return {"status": status}

    async def pr_for(params: dict) -> dict:
        info = orch.pr_for(params.get("repo"), params.get("branch"))
        return {"pr": info.to_dict() if info is not None else None}

    async def prs_for(params: dict) -> dict:
        infos = orch.prs_for(params.get("session_id"))
        return {"prs": [i.to_dict() for i in infos]}

    import inspect

    async def prs_for_many(params: dict) -> dict:
        by_sid = orch.prs_for_many(params.get("session_ids") or [])
        if inspect.isawaitable(by_sid):
            by_sid = await by_sid
        return {"prs": {sid: [i.to_dict() for i in infos] for sid, infos in by_sid.items()}}

    async def all_prs(params: dict) -> dict:
        items = orch.all_prs()
        if inspect.isawaitable(items):
            items = await items
        return {"prs": [p.to_dict() for p in items]}

    async def pr_detail(params: dict) -> dict:
        result = orch.pr_detail(params["repo"], params["number"])
        if inspect.isawaitable(result):
            result = await result
        return {"detail": result}

    async def all_repos_stage_models(params: dict) -> dict:
        models = orch.all_repos_stage_models()
        if inspect.isawaitable(models):
            models = await models
        return {"models": {k: v.to_dict() for k, v in models.items()}}

    async def all_merge_trains(params: dict) -> dict:
        trains = orch.all_merge_trains()
        if inspect.isawaitable(trains):
            trains = await trains
        return {"trains": {k: v.to_dict() for k, v in trains.items()}}

    async def latest_queue_entries(params: dict) -> dict:
        import dataclasses
        queues = orch.latest_queue_entries()
        if inspect.isawaitable(queues):
            queues = await queues
        return {"queues": {
            repo: [dataclasses.asdict(e) for e in entries]
            for repo, entries in queues.items()
        }}

    async def main_tip_lane_health(params: dict) -> dict:
        result = orch.main_tip_lane_health()
        if inspect.isawaitable(result):
            result = await result
        return {"health": result}

    async def check_insights(params: dict) -> dict:
        result = orch.check_insights(params["repo"], params.get("window", "7d"))
        if inspect.isawaitable(result):
            result = await result
        return result

    async def ready_merge(params: dict) -> dict:
        result = orch.ready_merge(params["repo"], params["number"])
        if inspect.isawaitable(result):
            result = await result
        return result

    async def merge_pr(params: dict) -> dict:
        result = orch.merge_pr(params["repo"], params["number"])
        if inspect.isawaitable(result):
            result = await result
        return result

    async def disable_auto_merge(params: dict) -> dict:
        result = orch.disable_auto_merge(params["repo"], params["number"])
        if inspect.isawaitable(result):
            result = await result
        return result

    async def deploy_config_list(params: dict) -> dict:
        result = orch.deploy_config_list()
        if inspect.isawaitable(result):
            result = await result
        return {"configs": result}

    async def deploy_config_put(params: dict) -> dict:
        result = orch.deploy_config_put(
            params["repo"], params["environments"], params.get("enabled", True)
        )
        if inspect.isawaitable(result):
            await result
        return {"ok": True}

    async def deploy_status(params: dict) -> dict:
        result = orch.deploy_status()
        if inspect.isawaitable(result):
            result = await result
        return {"status": result}

    register_rpc(app, "ensure_driver", ensure_driver)
    register_rpc(app, "ring_covers", ring_covers)
    register_rpc(app, "ring_tail", ring_tail)
    register_rpc(app, "list_sessions", list_sessions)
    register_rpc(app, "get_session", get_session)
    register_rpc(app, "find_assistant", find_assistant)
    register_rpc(app, "create_session", create_session)
    register_rpc(app, "send_prompt", send_prompt)
    register_rpc(app, "pr_for", pr_for)
    register_rpc(app, "prs_for", prs_for)
    register_rpc(app, "prs_for_many", prs_for_many)

    register_rpc(app, "all_prs", all_prs)
    register_rpc(app, "pr_detail", pr_detail)
    register_rpc(app, "all_repos_stage_models", all_repos_stage_models)
    register_rpc(app, "all_merge_trains", all_merge_trains)
    register_rpc(app, "latest_queue_entries", latest_queue_entries)
    register_rpc(app, "main_tip_lane_health", main_tip_lane_health)
    register_rpc(app, "check_insights", check_insights)
    register_rpc(app, "ready_merge", ready_merge)
    register_rpc(app, "merge_pr", merge_pr)
    register_rpc(app, "disable_auto_merge", disable_auto_merge)
    register_rpc(app, "deploy_config_list", deploy_config_list)
    register_rpc(app, "deploy_config_put", deploy_config_put)
    register_rpc(app, "deploy_status", deploy_status)

    async def automation_actionable(params: dict) -> dict:
        items = await orch.automation_actionable(params["automation_id"])
        return {"items": items}

    register_rpc(app, "automation_actionable", automation_actionable)

    async def _maybe_await(r):
        return await r if inspect.isawaitable(r) else r

    # Methods whose return value is already JSON-safe (bool / None / str / list-of-dicts).
    _SIMPLE = [
        "probe_mcp", "list_browsers", "mcp_status_for", "reconnect_mcp_everywhere",
        # D-4 Changes pane: a camelCase dict of JSON scalars, computed on the daemon
        # that owns the session's worktree.
        "session_diff",
        # D-7 @-files / Files tab: {files, truncated} and {path, text, binary, truncated,
        # size}, read on the owning daemon. A refused read raises FileAccessError, whose
        # error_data carries its code across the envelope.
        "session_files", "session_file",
        # D-20 content search: {matches, truncated, timedOut} from `git grep` on the
        # owning daemon; FileAccessError (FILE_NOT_FOUND / BAD_REGEX / BAD_QUERY /
        # SEARCH_FAILED) as above.
        "session_file_search",
        # D-21: {refs: [{ref, reason, sha, createdAt, restoreCommand}]}
        # — a live or archived session's recovery refs, read from the clone on the
        # owning daemon.
        "session_recovery_refs",
        # D-13 memory-file viewer: {path, type, text, truncated, editable}, read on the
        # daemon that owns the session's loaded set. A refusal raises MemoryFileError,
        # whose error_data carries its code.
        "memory_file",
        # #3487 SendUserFile ingest: {files: [{path, url, mediaType, reason}]}, from the
        # replay and files on the owning daemon. A missing call raises SentFileError,
        # whose error_data carries its code.
        "sent_files",
        # D-18 dev servers: {host, servers} detected from this daemon's /proc, and the
        # preview open on this daemon's virtual display ({ok, port, url}). A refusal
        # raises DevServerError, whose error_data carries the code.
        "dev_servers", "open_dev_server",
        # D-19 worktree controls: the preflight facts, Discard and Repair, run on the
        # daemon that owns the session's worktree. A refusal raises WorktreeControlError,
        # whose error_data carries the code (and, after a snapshot, the recovery refs).
        "worktree_preflight", "discard_worktree", "repair_worktree",
        # D-23 sandbox: the facts ({..., preflight}) and the toggle, run on the daemon that
        # owns the session (its record, its host's preflight, its live client). A refusal
        # raises SandboxError, whose error_data carries the code and reason.
        "sandbox_facts", "set_session_sandbox",
        # ...and THIS host's {ok, reason} readiness, asked of a move's target (D-17).
        "sandbox_host_readiness",
        # D-8 Fork from here: {sessionId, prefill}, created on the daemon that owns
        # the source (its transcript, turn anchors and worktree). A refusal raises
        # ForkError / ForkWorktreeError, whose error_data carries the code.
        "fork_session",
        # D-9 Rewind to here: the rewind result / {ok}, run on the daemon that owns the
        # session (its live client, transcript, worktree and undo backups). A refusal
        # raises RewindError, whose error_data carries the code (and CLI reason).
        "rewind_session", "undo_rewind",
        # D-14 fast mode: {enabled}, applied on the daemon that owns the live client. A
        # refusal raises SettingsError, whose error_data carries the code.
        "set_fast_mode",
        # Remote Control: {enabled, url}, applied on the daemon that owns the live client.
        # A refusal raises RemoteControlError, whose error_data carries the code.
        "set_remote_control",
        # ...and the app default changed: {sessions, failed} for THIS daemon's followers
        # (the edge fans it out to every host).
        "apply_remote_control_default",
        # D-16a output style: {style}, applied on the daemon that owns the live client
        # and the CLI's style list. A refusal raises SettingsError (code in error_data).
        "set_output_style",
        # D-16b MCP per-tool toggle: the servers list, applied on the daemon that owns the
        # live client and its tool list. A refusal raises SettingsError (code in error_data).
        "set_mcp_tool",
        # D-17 move to host: each step of the edge's saga, routed to one host
        # explicitly. JSON-scalar dicts in and out; a refusal or failure raises
        # MoveError, whose error_data carries the code (and dirty paths / tasks).
        "transfer_preflight", "transfer_export", "transfer_import", "transfer_finalize",
        "resume_interrupted", "reload_session", "rotate_to_best", "set_account_pin", "rename_session", "note_user_interaction", "set_autopilot_paused", "set_pr_autofix_paused", "set_auto_archive_opt_out", "set_auto_resume_opt_out", "dismiss_suspected_complete", "interrupt",
        # Session snooze: the snooze dict is JSON scalars, built at the edge/tool.
        "snooze_session", "wake_session",
        "stop_subagent",
        "set_permission_mode", "set_model_for_session",
        "cancel_queued", "send_queued_now", "resolve_permission", "answer_question",
        "resolve_transcript_path", "transcript_search_text",
        # D-11 in-session search: {hits, truncated, totalTurns} of JSON scalars, from
        # the replay on the owning daemon. An unknown session raises KeyError.
        "transcript_search",
        "has_transcript",
        "pending_questions", "orphaned_interaction", "pop_pending_initial_prompt",
        "repark_pending_initial_prompt",
        "command_catalog", "run_command", "list_archived",
        # FR-404: "pending" | "stuck" | None for a permanent delete that kept its row,
        # and the {id: state} map of every such row on this host.
        "delete_state", "pending_delete_states",
        # Task 8.4 (spec v2 §4.7 Pack N): post_notice returns bool — already
        # JSON-safe, no bespoke handler needed.
        "post_notice",
        "latest_suggestions", "latest_suggestions_many",
        "generate_suggestions_now", "seed_idle_suggestions",
        "latest_summary", "latest_summary_many",
        "begin_drain", "drain_status",
        "live_session_load", "live_session_counts",
        "snapshot_deploy", "restore_deploy", "resume_recovery_status", "startup_report",
        "request_pr_fix",
        "automation_statuses", "automation_overview", "capacity_readout", "automation_trigger", "automation_inbox", "pr_doctor_job",
        "consolidation_candidates", "automation_consolidate",
        "backlog_candidates", "backlog_runner_dispatch",
        "copilot_add_start", "copilot_add_status", "copilot_add_cancel",
        # Process-backed (Copilot / Codex) quota: a snapshot dict or None.
        "process_quota_refresh",
        # Codex (OpenAI): model list, quota windows, and the revocation fan-out.
        # All three return plain dicts of JSON scalars — no credential ever crosses
        # this transport (the runner gets its envelope from the authority directly,
        # over its own mTLS connection, never through the edge).
        "codex_models", "codex_account_status", "codex_invalidate_credentials",
        "codex_validate_model", "refine_prompt_codex",
        # D-16c: one Claude plugin/marketplace op on this host — an outcome dict of JSON
        # scalars ({outcome, failureCode?, message?, version?, marketplace?}).
        "plugin_op",
        # D-16c follow-up (#3314): push reload_plugins into this host's live Claude sessions
        "reload_plugins_live",
        "session_queue_move", "session_queue_cancel", "start_queued_now", "session_queue_positions", "maybe_start_queued",
        "git_credential_alerts", "dismiss_git_credential_alert",
        "list_adoptable_candidates", "migrate_archive_home", "cloned_repos",
        # pm onboarding seams (phase 2, 2026-08-31) — pm_classify_run returns int
        "pm_classify_run",
        # certify a harvested one-shot session `complete` on the host that owns
        # its driver (forwarded by the primary's chained ingest; returns None)
        "certify_harvested_complete",
        # advance map_proposed → map_merged (returns None, JSON-safe)
        "pm_advance_map_merged",
        # advance map_merged/classifying → live (returns None, JSON-safe)
        "pm_advance_live",
    ]

    def _make_simple(method_name):
        async def handler(params: dict):
            return await _maybe_await(getattr(orch, method_name)(**params))
        return handler

    for _m in _SIMPLE:
        register_rpc(app, _m, _make_simple(_m))

    async def mcp_reconnect(params: dict):
        # Exceptions do not keep their type across the RPC hop: answer an error-shaped
        # dict that RemoteOrchestrator.mcp_reconnect re-raises as LookupError / ValueError.
        try:
            return await _maybe_await(orch.mcp_reconnect(**params))
        except LookupError:
            return {"error": "not_live"}
        except ValueError as exc:
            return {"error": "reconnect_failed", "message": str(exc)[:300]}

    register_rpc(app, "mcp_reconnect", mcp_reconnect)

    async def mcp_toggle(params: dict):
        # Same error-shaped-dict contract as mcp_reconnect (RemoteOrchestrator.mcp_toggle re-raises).
        try:
            return await _maybe_await(orch.mcp_toggle(**params))
        except LookupError:
            return {"error": "not_live"}
        except ValueError as exc:
            return {"error": "toggle_failed", "message": str(exc)[:300]}

    register_rpc(app, "mcp_toggle", mcp_toggle)

    async def transcript_path(params: dict) -> str | None:
        # Sync stat + glob over the account's projects tree, which is the sshfs mount on a
        # session host. Run inline (the _SIMPLE path) it parked the daemon loop on a stalled
        # mount and starved every other RPC, creds_sync included (#2852). Same offload as
        # resolve_transcript_path; transcript_path only .get()s _drivers/_records.
        # _maybe_await keeps the _SIMPLE contract for an orchestrator whose method is async.
        return await _maybe_await(await asyncio.to_thread(orch.transcript_path, **params))

    register_rpc(app, "transcript_path", transcript_path)

    async def transcript_source(params: dict) -> list:
        # The replay resolver (a fork child reads its source to the fork point); the
        # same off-loop treatment as transcript_path, which it calls first.
        path, until_uuid = await _maybe_await(
            await asyncio.to_thread(orch.transcript_source, **params))
        return [path, until_uuid]

    register_rpc(app, "transcript_source", transcript_source)

    import dataclasses

    async def pm_onboarding_counts(params: dict) -> dict:
        # pm_onboarding_counts returns a ProjectOnboardingView frozen dataclass —
        # NOT JSON-native. Convert via dataclasses.asdict before the transport's
        # json.dumps sees it (the _SIMPLE path would raise TypeError here).
        view = await _maybe_await(orch.pm_onboarding_counts(**params))
        return dataclasses.asdict(view)

    async def pm_onboard_spawn_map(params: dict) -> dict | None:
        # pm_onboard_spawn_map returns a session-record OBJECT (or None) — also
        # not JSON-native. Strip to {"id": ...} which is all the API layer needs.
        rec = await _maybe_await(orch.pm_onboard_spawn_map(**params))
        if rec is None:
            return None
        return {"id": getattr(rec, "id", None)}

    async def pm_onboard_spawn_constitution(params: dict) -> dict | None:
        # Same wire shape as pm_onboard_spawn_map — strip the session record to
        # {"id": ...}, the only field the API layer needs.
        rec = await _maybe_await(orch.pm_onboard_spawn_constitution(**params))
        if rec is None:
            return None
        return {"id": getattr(rec, "id", None)}

    register_rpc(app, "pm_onboarding_counts", pm_onboarding_counts)
    register_rpc(app, "pm_onboard_spawn_map", pm_onboard_spawn_map)
    register_rpc(app, "pm_onboard_spawn_constitution", pm_onboard_spawn_constitution)

    async def sdlc_materialize_apply(params: dict) -> dict:
        # Not in _SIMPLE: the orchestrator method is private (it is a seam, not
        # part of the public session API), and getattr-by-name there would have to
        # carry the underscore into the wire protocol. The result is a plain dict
        # of JSON scalars.
        return await _maybe_await(orch._sdlc_materialize_apply(**params))

    register_rpc(app, "sdlc_materialize_apply", sdlc_materialize_apply)

    async def pm_issue_decision(params: dict) -> dict:
        return await _maybe_await(orch._pm_issue_decision(**params))

    register_rpc(app, "pm_issue_decision", pm_issue_decision)

    async def pm_issue_close(params: dict) -> dict:
        return await _maybe_await(orch._pm_issue_close(**params))

    register_rpc(app, "pm_issue_close", pm_issue_close)

    async def pm_board_status(params: dict) -> dict:
        return await _maybe_await(orch._pm_board_status(**params))

    register_rpc(app, "pm_board_status", pm_board_status)

    async def pm_remove_dependency(params: dict) -> dict:
        # Private seam, same reasoning as sdlc_materialize_apply above.
        return await _maybe_await(orch._pm_remove_dependency(**params))

    register_rpc(app, "pm_remove_dependency", pm_remove_dependency)

    async def pm_sync_wake(params: dict):
        await _maybe_await(orch.pm_sync_wake())
        return {"ok": True}

    register_rpc(app, "pm_sync_wake", pm_sync_wake)

    async def permanent_delete(params: dict):
        result = await orch.permanent_delete(params["session_id"])
        app.state.evict(params["session_id"])
        return result

    register_rpc(app, "permanent_delete", permanent_delete)

    async def archive_session(params: dict):
        # Free the stream's replay ring: an archived session has no live viewer to
        # resume, and without this every session that ever ran held its ring until
        # the daemon restarted (#2891). release_ring keeps the seq counter so an
        # unarchived session continues its seq space instead of restarting at 0.
        result = await _maybe_await(orch.archive_session(**params))
        app.state.release_ring(params["session_id"])
        return result

    register_rpc(app, "archive_session", archive_session)

    async def unarchive(params: dict) -> dict:
        rec = await orch.unarchive(**params)
        return {"session": rec.to_dict() if rec is not None else None}

    async def adopt_session(params: dict) -> dict:
        rec, metadata = await orch.adopt_session(**params)
        return {"record": rec.to_dict(), "metadata": metadata}

    async def transcript_events(params: dict) -> dict:
        events = await orch.transcript_events(**params)
        return {"events": [e.to_wire() for e in events]}

    async def transcript_window(params: dict) -> dict | None:
        # The daemon resolves the transcript path AND replays it in-process — the
        # edge (now potentially on a different host) never touches the path itself
        # (see server/api/sessions.py's _search_ids note on the cross-host hazard).
        window = await orch.transcript_window(**params)
        if window is None:
            return None
        # Events are real ev.* objects here (in-process replay); serialize the same
        # way transcript_events does. hasattr guards a future where orch.transcript_window
        # might already hand back wire dicts, matching api/sessions.py's own _wire().
        return {
            "events": [e.to_wire() if hasattr(e, "to_wire") else e for e in window.events],
            "earliestTurn": window.earliest_turn,
            "totalTurns": window.total_turns,
        }

    async def engine_replay_window(params: dict) -> dict | None:
        # The attach-path sibling of transcript_window, for an engine whose history
        # lives behind the daemon (a Codex thread is readable only by the app-server
        # that owns it). Same serialization, so both replay shapes stay identical on
        # the wire and the edge rebuilds one ReplayWindow either way.
        window = await orch.engine_replay_window(**params)
        if window is None:
            return None
        return {
            "events": [e.to_wire() if hasattr(e, "to_wire") else e for e in window.events],
            "earliestTurn": window.earliest_turn,
            "totalTurns": window.total_turns,
        }

    async def resolve_model_approval(params: dict) -> dict:
        # .get, not [] — an older client that omits "model" (pre-counter-offer)
        # must still work; None means "approve exactly what was requested".
        rec = await orch.resolve_model_approval(
            params["session_id"], params["decision"], model=params.get("model"),
            identity=params["identity"])
        return {"session": rec.to_dict()}

    register_rpc(app, "unarchive", unarchive)
    register_rpc(app, "adopt_session", adopt_session)
    register_rpc(app, "transcript_events", transcript_events)
    register_rpc(app, "transcript_window", transcript_window)
    register_rpc(app, "engine_replay_window", engine_replay_window)
    register_rpc(app, "resolve_model_approval", resolve_model_approval)

    async def usage(params: dict) -> dict:
        u = await orch.usage(params["name"])
        return {"usage": u.to_dict() if u is not None else None}

    async def pending_permissions(params: dict):
        return orch._registry.pending(params["session_id"])

    async def active_session_count(params: dict):
        return orch.active_session_count()

    register_rpc(app, "usage", usage)
    register_rpc(app, "pending_permissions", pending_permissions)
    register_rpc(app, "active_session_count", active_session_count)
