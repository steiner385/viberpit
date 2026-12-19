"""Shared in-memory record type for a managed ViberPit session.

Kept separate from the DB model (server.db.models.Session) so that rotation,
usage, and WS layers can import this without pulling in SQLAlchemy.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from server.sessions.engine import AgentEngine, parse_agent_engine
from server.sessions.usage_stall import is_usage_stalled
from server.time_iso import iso_utc

# Sentinel identity for internal/background callers (rehydrate, dispatch, eager
# re-launch) that act with no authenticated user. Single source of truth so the
# magic string isn't duplicated across orchestrator/remote/driver — and so the
# "is this a real user?" check (which gates re-threading identity onto a resumed
# driver) has one definition. A driver built under this identity registers
# AskUserQuestion/permission answers under it, so a real user attaching later must
# upgrade it (see SessionOrchestrator.ensure_driver) or their answers are rejected.
SYSTEM_IDENTITY = "system"

# Original pre-restart status is normalized to "idle" by rehydrate(); these are the
# subset that represents genuinely dropped WORK (vs awaiting-human waiting_input /
# waiting_question / ready_review, which normalize identically but must NOT be nudged).
RESUME_ELIGIBLE_STATUSES = frozenset({"in_progress", "working", "condensing"})


def is_resumable(interrupted_by_restart: bool, interrupted_from_status: str | None,
                 lost_hold: dict | None) -> bool:
    """Whether a restart-interrupted session may be resumed (spec 002 FR-306).

    The one predicate behind ``_resume_eligible``, the ``resumable`` flag of both
    serializers and the card's Resume button. Dropped WORK always qualifies; an
    awaiting-human status qualifies only when the restart left the lost ask's content
    (``lost_hold``) — then the nudge can hand it back and have the agent re-raise it.
    Without that content the session has nothing to re-ask and stays put."""
    if not interrupted_by_restart:
        return False
    if interrupted_from_status in RESUME_ELIGIBLE_STATUSES:
        return True
    return bool(lost_hold and lost_hold.get("content"))

# The full ViberPit session permission-mode vocabulary — the single source of
# truth for "what modes exist". The first four are ViberPit-native (gated by
# PermissionRegistry.request); the last two share the Claude Agent SDK's own
# vocabulary and pass through to its permission engine (see
# server.sessions.permissions._SDK_PASSTHROUGH_MODES / to_sdk_permission_mode).
# Defined here (a dependency-light module) so API validators and the SDLC
# governance tier resolver reference ONE list instead of drifting copies
# (constitution VI: single source of truth / no dead code).
VALID_SESSION_MODES = frozenset({
    "interactive", "auto", "allowlist", "full-auto",
    "acceptEdits", "bypassPermissions",
})

ASSISTANT_KIND = "assistant"
# A drawer thread's name until the turn-end auto-namer titles the conversation (the
# History list's label). Threads archived before titling existed still carry it; the
# daemon's one-shot backfill (`_backfill_assistant_titles`) titles those.
ASSISTANT_PLACEHOLDER_NAME = "Assistant"


# `SessionRecord.auto_archive_opt_out_reason` value for a session whose creator
# unticked "Auto-archive" at dispatch. Sibling of the orchestrator's
# "manual-unarchive" (a human unarchived it); both are read as one truthy gate by
# the completion auto-archive path, so a new reason never needs a new branch there.
AUTO_ARCHIVE_OPT_OUT_CREATE = "create-opt-out"

# Another sibling: a human flipped the mid-session "Disable auto-archive" toggle
# (see SessionOrchestrator.set_auto_archive_opt_out / POST .../auto-archive) rather
# than opting out at dispatch or by unarchiving. Same truthy gate, no new branch.
AUTO_ARCHIVE_OPT_OUT_SESSION_TOGGLE = "session-toggle"

# How many turns' fork anchors (D-8) a SessionRecord keeps in memory. Older turns
# still resolve: SessionOrchestrator.resolve_turn_anchor rebuilds from the transcript.
TURN_ANCHOR_CAP = 500

# How many user turns' CLI prompt uuids (D-9 rewind targets) a SessionRecord keeps in
# memory. Older ones still resolve: SessionOrchestrator.resolve_prompt_uuid rebuilds
# from the transcript.
PROMPT_UUID_CAP = 500


@dataclass
class SessionRecord:
    """In-memory view of a running session — mirrors the DB row but stays process-local."""

    id: str                  # UUID, also the session key in SessionOrchestrator/ClaudeAgentDriver
    name: str                # user-visible label
    account: str             # current account name (updated on rotation)
    engine: AgentEngine      # native executable owning the conversation
    engine_session_id: str   # native id passed to resume on rotation/recovery
    cols: int
    rows: int
    cwd: str
    # Fields with defaults so existing create_session constructions keep compiling
    repo: str | None = None          # GitHub nameWithOwner this session works on (None = scratch)
    branch: str | None = None        # per-session worktree branch (joins to PR headRefName)
    origin: str | None = None        # automation_id that spawned this session (None = human-created)
    origin_ref: str | None = None    # automation's reference key (e.g. "owner/repo#123")
    assisted_by: str | None = None   # automation_id that has acted on this session (e.g. "autopilot")
    parent_session_id: str | None = None      # dispatching parent session (child-session spec §4.1); None = root
    parent_notified_status: str | None = None # last child status reported to the parent (§4.4 idempotency)
    detached: bool = False          # no live driver — DERIVED on read (orchestrator._sync_detached), never hand-set
    status: str = "idle"             # idle / in_progress / condensing / waiting_input / ready_review / done / waiting_external / limited / ended
    name_is_auto: bool = True        # False once the user manually renames the session
    permission_mode: str = "interactive"
    created_at: datetime | None = None
    updated_at: datetime | None = None   # generic row-write time; mirrors DB Session.updated_at (archivedAt)
    last_turn_at: datetime | None = None  # last turn's response; drives the "active … ago" label (see ACTIVITY_STATUSES)
    adopted_in_place: bool = False   # resumed in original cwd, no worktree (adopted session)
    sub_agents: list | None = None   # [{agentId,parentAgentId,agentType,description,status}], refreshed at status changes
    # Open background work snapshot ({items, wakeup, wakeupAt} — background_tasks.
    # background_work_snapshot), refreshed at turn end and on task start/end. None =
    # nothing open. Drives the "Background" chip (#2635).
    background_work: dict | None = None
    model: str | None = None         # persisted model alias/id; None = account default
    reasoning_effort: str | None = None  # engine-native effort; None = model default
    # Requested model held pending human approval while status == "pending_approval"
    # (the launch gate parks a gated tier here rather than spawning it — see
    # SessionOrchestrator._hold_for_approval). Mirrors DB Session.pending_model; None
    # once approved/rejected. Distinct from `model` (which stays None until approval).
    pending_model: str | None = None
    pending_model_reason: str | None = None
    # Identity that requested `pending_model`; "session:self" means the session asked
    # for itself (vs. a human requesting on its behalf). Mirrors DB
    # Session.pending_model_requested_by.
    pending_model_requested_by: str | None = None
    # transient: a "switch after this turn" model change has been handed to the SDK
    # (set_model without an interrupt) but the in-flight turn is still on the old model —
    # the binary applies it on the NEXT turn. Cleared when the turn ends (see
    # SessionOrchestrator._settle_model_pending). Never a DB column: a daemon restart
    # drops the turn anyway and resume re-applies `model` before any new turn.
    model_pending: bool = False
    # transient: re-applying `model` to a rebuilt driver (resume/rotation) failed, so the
    # process may be on the launch default while `model` still names the user's pick
    # (#2594). send_prompt retries once before the next turn. Never a DB column: a
    # daemon restart rebuilds the driver, which re-applies `model` anyway.
    model_unapplied: bool = False
    account_pinned: bool = False      # user pinned the account (skips usage-ceiling rotation)
    launched_by_human: bool | None = None   # a person launched it (Claude in Chrome eligibility marker)
    active_goal: str | None = None    # active /goal condition; None = no goal
    inferred_goal: str | None = None  # LLM-inferred goal (middle effective_goal tier)
    # The dispatch prompt, mirroring DB Session.initial_prompt. The completion bar and
    # goal inference read it to honour an explicit no-PR dispatch (an investigation);
    # without it on the record those reads were silently None (#2600).
    initial_prompt: str | None = None
    autopilot_paused: bool = False    # per-session autopilot opt-out (True = pinned to manual)
    pr_autofix_paused: bool = False   # per-session PR Doctor opt-out (D-14); the row is authoritative
    # Per-session veto of the restart auto-resume (spec 002 FR-306). None/False = resume
    # normally; True = leave this session on its interrupted banner. The row is authoritative.
    auto_resume_opt_out: bool | None = None
    kind: str | None = None           # "assistant" for the AI-drawer session; None = coding session
    owner_identity: str | None = None # identity owning an assistant thread (idempotency key)
    # Monotonic time of the last prompt or `activity` WS frame. In-memory only — drives
    # the assistant idle reap; never a DB column (a restart resets it, which is fine:
    # the reap re-arms from the next interaction).
    last_activity_at: float | None = None
    # Sticky auto-archive opt-out reason. None = eligible for auto-archive; "manual-unarchive"
    # = a human unarchived this session, so it is never auto-archived again (see orchestrator);
    # AUTO_ARCHIVE_OPT_OUT_CREATE = the creator unticked "Auto-archive" at dispatch.
    auto_archive_opt_out_reason: str | None = None
    # Durable record that a session resolved it will NOT open a PR — either it finished
    # without one ("not-needed") or cancelled the PR work ("cancelled"). None = unresolved.
    # Reason token may carry ": detail" for audit. Source distinguishes the deterministic
    # marker from the probabilistic classifier. None until explicitly set.
    pr_resolution: str | None = None
    pr_resolution_source: str | None = None
    # Why the queue drain ended this session before it ever started (#947): DB
    # Session.last_spawn_failure, ``spawn_failure.SpawnFailure.to_detail()``. None
    # for every session that started.
    last_spawn_failure: dict | None = None
    # `mark_no_pr`'s one-sentence reason (DB Session.pr_resolution_note), written with
    # the resolution and never on its own. The completion bar accepts a reasoned
    # self-claim instead of re-nudging it (#2915/#2917/#2918).
    pr_resolution_note: str | None = None
    # The session's own one-line `hand_back(reason)` (#2321), mirroring DB
    # Session.hand_back_reason. Only meaningful alongside status == "handed_back":
    # _persist_status writes the pair together and clears this on any other status.
    hand_back_reason: str | None = None
    # The suspected-complete overlay (DB Session.suspected_complete_reason): the
    # completion bar's reason when a handed-back session's ask was a pure status
    # report and a merged/armed PR says the objective is met. Same lifetime rule as
    # hand_back_reason — only meaningful with status == "handed_back", cleared on any
    # other status write and by the user's dismiss.
    suspected_complete_reason: str | None = None
    # Fleet host that runs this session, mirroring DB Session.host (stamped at
    # creation by the dispatcher; None for pre-fleet rows and primary-local spawns).
    # Ownership input for host-partitioned recovery (#852): a daemon must not
    # rotate/sweep a session whose driver lives on another live fleet host.
    host: str | None = None
    # "native" | "virtual" | None — where this session's GUI renders (spec
    # 2026-09-06-native-display-routing). Mirrors DB Session.display_mode; None on
    # pre-feature rows and reads as virtual everywhere.
    display_mode: str | None = None
    # Why a would-be-native session went virtual (display_policy.resolve_display_decision);
    # mirrors DB Session.display_fallback_reason. None = no fallback.
    display_fallback_reason: str | None = None
    # The fleet host whose desktop a "remote" session renders on; mirrors DB
    # Session.display_target_host. None unless display_mode == "remote".
    display_target_host: str | None = None
    # Move to host (D-17). ``moving_to``: the target host while a move is in flight
    # (the edge overlays its live saga state on every read); ``moved_from`` / ``moved_at``:
    # the last completed move, mirroring the DB columns of the same names.
    moving_to: str | None = None
    moved_from: str | None = None
    moved_at: datetime | None = None
    # Wall-clock time the user last steered this session (prompt/answer/permission/typing ping).
    # Drives autopilot human-deference + the cooldown badge. In-memory/process-local ONLY: NOT in
    # to_dict/from_dict, NOT a DB column — a 120s window is meaningless across a restart.
    last_user_interaction_at: datetime | None = None
    usage_unverified: bool = False    # transient: account picked without a usage read (optimistic)
    # transient (issue #434): set by rehydrate() when this session's mid-turn status
    # (working/in_progress/condensing) was normalized to idle on daemon boot — i.e. a
    # daemon restart dropped its in-flight turn. Lets the dashboard label it "interrupted
    # by daemon restart — re-send to resume" instead of a generic idle/"Turn failed" card.
    # Cleared on the next turn (see SessionOrchestrator._persist_status). Never persisted.
    interrupted_by_restart: bool = False
    # transient companion to interrupted_by_restart: the ORIGINAL pre-restart status
    # (before rehydrate normalized it to "idle"). Drives resume-eligibility only — a
    # session is resumable iff it was flagged AND this is in RESUME_ELIGIBLE_STATUSES.
    # Never persisted; cleared with the flag on the next turn.
    interrupted_from_status: str | None = None
    # transient (FR-305/FR-406, #947): the pending ask a daemon restart killed, set by
    # rehydrate() from the durable hold it marked lost — ``holds.hold_detail``:
    # {kind, content, holdId, createdAt}. Lets the card show WHAT was being asked, not
    # just that something was. Cleared with interrupted_by_restart on the next
    # non-idle status (the row of record is the `hold_lost` timeline event).
    lost_hold: dict | None = None
    # Why the session is parked (a _pause_session reason token, or
    # "pinned_account_limited" for the `limited` overlay) and the earliest known
    # usage reset (naive UTC). Persisted so a poll/reload keeps the cause; cleared by
    # _persist_status on any non-stalled status. See server/sessions/usage_stall.py.
    paused_reason: str | None = None
    paused_until: datetime | None = None
    # Snooze overlay ({at, until, reason, by} — server/sessions/snooze.py), None = awake.
    # Unlike paused_*, no status write clears it: only a wake does. Persisted.
    snooze: dict | None = None
    authored_branches: list[str] = field(default_factory=list)  # feature branches → multi-PR badges
    # (repo, head branch) of PRs this session shared via `share_artifact` in a repo OTHER
    # than its own (#2663). In-memory only: the bar re-learns them if the session
    # re-shares; the poller cache is keyed (repo, branch) so these ride the same path.
    foreign_pr_refs: list[tuple[str, str]] = field(default_factory=list)
    # Last EXACT context-window occupancy from the SDK (the `/context` data), refreshed
    # each turn. Persisted + replayed on attach so a reloaded/idle session shows real
    # remaining context instead of the per-call approximation — which divides by a window
    # guessed from the model string and reads 0% for a 1M session whose API-stripped model
    # id ("claude-opus-4-8", no `[1m]`) looks like a 200k window. None until a turn reports it.
    context_used_tokens: int | None = None
    context_max_tokens: int | None = None
    # Last-known slash-command catalog (list of wire dicts from build_catalog),
    # cached whenever the session is live. Persisted + replayed on attach so a
    # DETACHED session (no live driver — the lazy-view path never resumes one)
    # can still populate the composer's command palette instead of showing an
    # empty autocomplete. None until the session has been live once.
    command_catalog: list | None = None
    # The CLI's loaded memory files (D-13) from the last context reading:
    # ``[{path, type, tokens}]`` in load order. Persisted + re-emitted on attach with the
    # context usage, and the allowlist of the owning-host memory-file viewer
    # (``memory_files.read_memory_file``). None until a Claude turn reports it.
    memory_files: list | None = None
    # Fast mode (D-14): the session's choice (persisted, re-applied at every spawn), and
    # the models the CLI's last ``initialize`` marked ``supportsFastMode`` — alias and
    # full id (``flag_settings.fast_mode_models``). The list is in-memory only (each CLI
    # start re-reports it); None until a Claude driver has started. Both ride to_dict so
    # the edge can serve ``fastModeAvailable`` (``flag_settings.supports_fast_mode``).
    fast_mode: bool = False
    fast_mode_models: list[str] | None = None
    # The CLI's LIVE fast-mode state (``flag_settings.live_fast_mode``): ``on`` | ``off`` |
    # ``cooldown`` (a fast-mode 429 dropped it to standard speed for ~10 min) and why it
    # is disabled (``out_of_credits`` …). In memory only — each CLI start/turn re-reports
    # it; None until one has. ``fast_mode`` stays the stored choice.
    fast_mode_state: str | None = None
    fast_mode_disabled_reason: str | None = None
    # Output style (D-16a): the session's choice (persisted, re-applied at every spawn;
    # None = the app default), the styles the CLI's last ``initialize`` listed
    # (``flag_settings.output_styles``; None until a Claude driver has started), and the
    # style the CLI is running now — its ``initialize.output_style``, then each live
    # change. The list and the live name are in memory only; all three ride to_dict so
    # the edge serves ``availableOutputStyles`` / ``outputStyle``.
    output_style: str | None = None
    output_styles: list[str] | None = None
    output_style_live: str | None = None
    # Sandbox (D-23, ``server/sessions/sandbox.py``): the session's recorded setting — the
    # effective value written at its first spawn (True/False), NULL for a row spawned
    # before D-23 (read as off) — and the last verification of its CLI: ``pending`` |
    # ``active`` | ``failed`` with the reason. All persisted; all ride to_dict.
    sandbox: bool | None = None
    sandbox_state: str | None = None
    sandbox_reason: str | None = None
    # Remote Control (``server/sessions/remote_control.py``): the session's override
    # (persisted; None = follow ``AppSettings.remote_control_default``), the claude.ai URL
    # the last enable returned (persisted; cleared on disable), and whether this session
    # can use it at all — engine, account provider, kind and kill switch, decided on the
    # daemon that owns it (it knows the account's provider). All ride to_dict.
    remote_control: bool | None = None
    remote_control_url: str | None = None
    remote_control_available: bool = False
    # Why this session cannot open a bridge although it is eligible — the CLI refused
    # (``remote_control.REASON_*``), e.g. an inference-only setup-token login. In memory
    # only: the daemon re-learns it (per account) from the next refusal after a restart.
    remote_control_unavailable_reason: str | None = None
    # The credential the session's CURRENT CLI actually launched with
    # (``account_auth.LAUNCH_*``: slot | setup | envelope | cfg | copilot), stamped by the
    # orchestrator's factory at every spawn. None = not recorded (rehydrated, adopted, Codex,
    # or a mirror from an older daemon) — read as "may own the slot's token family". Rides
    # to_dict so the refresh authority can judge a remote host's sessions too.
    launch_credential: str | None = None
    # The CLI's last ``initialize`` model rows (``flag_settings.model_options``), so a
    # detached session can still check an effort against its model's levels. Daemon-
    # local ONLY — not in to_dict, never a column: ``set_model_for_session`` runs on the
    # owning daemon. None until a Claude driver has started there.
    model_options: list | None = None
    # The current model's ``supportedEffortLevels`` as mirrored from the owning daemon
    # (``effort_levels_now`` computes it from ``model_options`` where those live). On the
    # edge only this mirror exists. None = the CLI has not said; [] = the model has none.
    supported_effort_levels: list[str] | None = None
    # Fork anchors (D-8): turn id -> the CLI transcript uuid that turn can be forked
    # from, fed live by the driver's TurnAnchor events and merged from the transcript
    # on a lookup miss (SessionOrchestrator.resolve_turn_anchor). Insertion-ordered and
    # bounded to the newest TURN_ANCHOR_CAP turns. Daemon-local ONLY — NOT in
    # to_dict/from_dict, never a DB column: the fork RPC resolves a turn on the owner
    # daemon, which is the process holding both this map and the transcript.
    turn_anchors: dict[str, str] = field(default_factory=dict)
    # (path, size, mtime_ns) of the transcript last merged into turn_anchors without
    # eviction, so a lookup miss against an unchanged transcript skips the re-parse.
    # Same daemon-local lifetime as turn_anchors.
    turn_anchors_rebuilt_at: tuple[str, int, int] | None = None
    # Rewind targets (D-9): user turn id -> the CLI prompt uuid (the transcript user
    # entry's uuid, which is also its file-checkpoint key), fed live by the driver's
    # UserPromptUuid events and merged from the transcript on a lookup miss
    # (SessionOrchestrator.resolve_prompt_uuid). Insertion-ordered, bounded to the newest
    # PROMPT_UUID_CAP turns; daemon-local ONLY, like turn_anchors and for the same reason.
    prompt_uuids: dict[str, str] = field(default_factory=dict)
    # (path, size, mtime_ns) of the transcript last merged into prompt_uuids without
    # eviction. Same daemon-local lifetime as prompt_uuids.
    prompt_uuids_rebuilt_at: tuple[str, int, int] | None = None
    # A fork child (D-8) that has not yet reported its own engine session id:
    # (source engine session id, transcript uuid to cut at). Every driver built for it
    # until then resumes the SOURCE as a fork (SessionOrchestrator._create_driver), so
    # no rebuild can ever resume the source's transcript unforked. Cleared once the
    # child's own id arrives. Persisted in the row's fork_source_engine_session_id /
    # fork_resume_at (restored by _record_from_row), so it survives a daemon restart;
    # deliberately NOT in to_dict/from_dict — only the owner daemon spawns drivers.
    fork_from: tuple[str, str] | None = None
    # This session was made by Fork from here (D-8); persisted as the row's
    # ``is_fork``. A fork is an ownership-lineage boundary (#3230): the automation
    # ownership walks never step from a fork up to its source, so an operation owning
    # the source neither fences the fork nor waits on it for its stopped-work proof
    # (ownership._lineage_parent / _lineage_children; child_sessions.steering_parent).
    is_fork: bool = False

    def record_turn_anchor(self, turn_id: str, uuid: str) -> None:
        """Remember *turn_id*'s anchor as the newest, evicting the oldest past the cap."""
        self.turn_anchors.pop(turn_id, None)
        self.turn_anchors[turn_id] = uuid
        while len(self.turn_anchors) > TURN_ANCHOR_CAP:
            del self.turn_anchors[next(iter(self.turn_anchors))]

    def record_prompt_uuid(self, turn_id: str, uuid: str) -> None:
        """Remember user turn *turn_id*'s prompt uuid as the newest, evicting the oldest
        past the cap."""
        self.prompt_uuids.pop(turn_id, None)
        self.prompt_uuids[turn_id] = uuid
        while len(self.prompt_uuids) > PROMPT_UUID_CAP:
            del self.prompt_uuids[next(iter(self.prompt_uuids))]

    @property
    def updated_at_iso(self) -> str | None:
        """The 'active … ago' wire timestamp: the last turn's response, falling back to
        creation. NOT the raw `updated_at` row-write column (which any write bumps → the
        '0s ago' pin). Single source for the dashboard freshness label — used by to_dict,
        the HTTP serializer (api/sessions.py), and the live WS status event (orchestrator)."""
        return iso_utc(self.last_turn_at or self.created_at)

    @property
    def rev_at(self) -> str | None:
        """Monotonic per-session ordering token for client poll↔WS reconciliation: the
        row-write time (`updated_at`, bumped on EVERY status persist), serialized. Distinct
        from `updated_at_iso` (freshness = last_turn_at). The client keeps whichever of the
        poll and the live WS patch carries the newer `rev_at`, so a stale in-flight poll
        cannot overwrite a fresher live status."""
        return iso_utc(self.updated_at)

    def effort_levels_now(self) -> list[str] | None:
        """The effort levels the CLI says the CURRENT model accepts — computed from the
        daemon-local ``model_options`` when present (so a model switch is reflected at
        once), else the mirrored copy an edge record carries. None = unknown."""
        if self.model_options is not None:
            from server.sessions import flag_settings
            return flag_settings.effort_levels({"models": self.model_options}, self.model)
        return self.supported_effort_levels

    def to_dict(self) -> dict:
        # `updatedAt` is the "active … ago" / last-activity time, matching the HTTP
        # serializer (server/api/sessions.py `_record_to_dict`): the last turn's response,
        # falling back to creation — NOT the raw `updated_at` row-write column (which any
        # write bumps → the "0s ago" pin). `lastTurnAt` below carries the raw turn time so
        # `from_dict` restores it faithfully over RPC.
        return {
            "id": self.id, "name": self.name, "account": self.account,
            "engine": self.engine.value,
            "engineSessionId": self.engine_session_id,
            # Temporary daemon→edge rolling-upgrade alias. Daemons deploy before
            # the edge, so the old edge still needs this key while the new edge
            # already understands ``engineSessionId``. Browser serializers never
            # expose it, and it is intentionally null for non-Claude engines.
            "claudeSessionId": (
                self.engine_session_id
                if self.engine is AgentEngine.CLAUDE_CODE
                else None
            ),
            "cols": self.cols, "rows": self.rows,
            "cwd": self.cwd, "repo": self.repo, "branch": self.branch, "detached": self.detached,
            "origin": self.origin, "origin_ref": self.origin_ref,
            "assistedBy": self.assisted_by,
            "parentSessionId": self.parent_session_id,
            "parentNotifiedStatus": self.parent_notified_status,
            "status": self.status, "nameIsAuto": self.name_is_auto,
            "permissionMode": self.permission_mode,
            "createdAt": iso_utc(self.created_at),
            "updatedAt": self.updated_at_iso,
            "lastTurnAt": iso_utc(self.last_turn_at),
            "lastUserInteractionAt": iso_utc(self.last_user_interaction_at),
            "revAt": self.rev_at,
            "adoptedInPlace": self.adopted_in_place,
            "model": self.model,
            "reasoningEffort": self.reasoning_effort,
            "pendingModel": self.pending_model,
            "pendingModelReason": self.pending_model_reason,
            "pendingModelRequestedBy": self.pending_model_requested_by,
            "modelPending": self.model_pending,
            "accountPinned": self.account_pinned,
            "launchedByHuman": self.launched_by_human,
            "activeGoal": self.active_goal,
            "inferredGoal": self.inferred_goal,
            "autopilotPaused": self.autopilot_paused,
            "prAutofixPaused": self.pr_autofix_paused,
            "autoArchiveOptOut": self.auto_archive_opt_out_reason,
            "prResolution": self.pr_resolution,
            "prResolutionSource": self.pr_resolution_source,
            "lastSpawnFailure": self.last_spawn_failure,
            "handBackReason": self.hand_back_reason,
            "suspectedCompleteReason": self.suspected_complete_reason,
            "host": self.host,
            "displayMode": self.display_mode,
            "displayFallbackReason": self.display_fallback_reason,
            "displayTargetHost": self.display_target_host,
            "movingTo": self.moving_to,
            "movedFrom": self.moved_from,
            "movedAt": iso_utc(self.moved_at),
            "usageUnverified": self.usage_unverified,
            "interruptedByRestart": self.interrupted_by_restart,
            "interruptedFromStatus": self.interrupted_from_status,
            "lostHold": self.lost_hold,
            "autoResumeOptOut": bool(self.auto_resume_opt_out),
            "resumable": is_resumable(self.interrupted_by_restart,
                                      self.interrupted_from_status, self.lost_hold),
            "pausedReason": self.paused_reason,
            "pausedUntil": iso_utc(self.paused_until),
            "usageStalled": is_usage_stalled(self.status, self.paused_reason),
            "snooze": dict(self.snooze) if self.snooze else None,
            "authoredBranches": list(self.authored_branches),
            "contextUsedTokens": self.context_used_tokens,
            "contextMaxTokens": self.context_max_tokens,
            "commandCatalog": self.command_catalog,
            "memoryFiles": self.memory_files,
            "fastMode": self.fast_mode,
            "fastModeModels": self.fast_mode_models,
            "fastModeState": self.fast_mode_state,
            "fastModeDisabledReason": self.fast_mode_disabled_reason,
            "outputStyle": self.output_style,
            "outputStyles": self.output_styles,
            "outputStyleLive": self.output_style_live,
            "sandbox": self.sandbox,
            "sandboxState": self.sandbox_state,
            "sandboxReason": self.sandbox_reason,
            "remoteControlOverride": self.remote_control,
            "remoteControlUrl": self.remote_control_url,
            "remoteControlAvailable": self.remote_control_available,
            "remoteControlUnavailableReason": self.remote_control_unavailable_reason,
            "launchCredential": self.launch_credential,
            "supportedEffortLevels": self.effort_levels_now(),
            # Carried over RPC so a fleet mirror of an assistant session is still
            # recognised by is_assistant() on the edge (list filtering, sweeps).
            "kind": self.kind,
            "ownerIdentity": self.owner_identity,
            "subAgents": self.sub_agents,
            "backgroundWork": self.background_work,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "SessionRecord":
        from datetime import datetime
        created = d.get("createdAt")
        last_turn = d.get("lastTurnAt")
        rev = d.get("revAt")
        return cls(
            id=d["id"], name=d["name"], account=d["account"],
            # Only an omitted field identifies an old daemon. An explicit null is
            # malformed current wire data and must not be relabelled as Claude.
            engine=parse_agent_engine(
                d["engine"] if "engine" in d else AgentEngine.CLAUDE_CODE),
            # ``claudeSessionId`` is accepted only at this daemon→edge rolling-
            # upgrade boundary. Browser payloads and all internal models use the
            # canonical engine-neutral key.
            engine_session_id=((d.get("engineSessionId")
                                if "engineSessionId" in d
                                else d.get("claudeSessionId")) or ""),
            cols=d["cols"], rows=d["rows"],
            cwd=d["cwd"], repo=d.get("repo"), branch=d.get("branch"), detached=d.get("detached", False),
            origin=d.get("origin"), origin_ref=d.get("origin_ref"),
            assisted_by=d.get("assistedBy"),
            parent_session_id=d.get("parentSessionId"),
            parent_notified_status=d.get("parentNotifiedStatus"),
            status=d.get("status", "idle"), name_is_auto=d.get("nameIsAuto", True),
            permission_mode=d.get("permissionMode", "interactive"),
            created_at=datetime.fromisoformat(created) if created else None,
            last_turn_at=datetime.fromisoformat(last_turn) if last_turn else None,
            last_user_interaction_at=(datetime.fromisoformat(d["lastUserInteractionAt"])
                                      if d.get("lastUserInteractionAt") else None),
            updated_at=datetime.fromisoformat(rev) if rev else None,
            adopted_in_place=d.get("adoptedInPlace", False),
            model=d.get("model"),
            reasoning_effort=d.get("reasoningEffort"),
            pending_model=d.get("pendingModel"),
            pending_model_reason=d.get("pendingModelReason"),
            pending_model_requested_by=d.get("pendingModelRequestedBy"),
            model_pending=bool(d.get("modelPending", False)),
            account_pinned=d.get("accountPinned", False),
            launched_by_human=d.get("launchedByHuman"),
            active_goal=d.get("activeGoal"),
            inferred_goal=d.get("inferredGoal"),
            autopilot_paused=bool(d.get("autopilotPaused", False)),
            pr_autofix_paused=bool(d.get("prAutofixPaused", False)),
            auto_resume_opt_out=bool(d.get("autoResumeOptOut")) or None,
            auto_archive_opt_out_reason=d.get("autoArchiveOptOut"),
            pr_resolution=d.get("prResolution"),
            pr_resolution_source=d.get("prResolutionSource"),
            last_spawn_failure=d.get("lastSpawnFailure"),
            hand_back_reason=d.get("handBackReason"),
            suspected_complete_reason=d.get("suspectedCompleteReason"),
            host=d.get("host"),
            display_mode=d.get("displayMode"),
            display_fallback_reason=d.get("displayFallbackReason"),
            display_target_host=d.get("displayTargetHost"),
            moving_to=d.get("movingTo"),
            moved_from=d.get("movedFrom"),
            moved_at=(datetime.fromisoformat(d["movedAt"]) if d.get("movedAt") else None),
            usage_unverified=d.get("usageUnverified", False),
            interrupted_by_restart=d.get("interruptedByRestart", False),
            interrupted_from_status=d.get("interruptedFromStatus"),
            lost_hold=d.get("lostHold"),
            paused_reason=d.get("pausedReason"),
            paused_until=(datetime.fromisoformat(d["pausedUntil"])
                          if d.get("pausedUntil") else None),
            snooze=d.get("snooze") or None,
            authored_branches=list(d.get("authoredBranches") or []),
            context_used_tokens=d.get("contextUsedTokens"),
            context_max_tokens=d.get("contextMaxTokens"),
            command_catalog=d.get("commandCatalog"),
            memory_files=d.get("memoryFiles"),
            fast_mode=bool(d.get("fastMode", False)),
            fast_mode_models=d.get("fastModeModels"),
            fast_mode_state=d.get("fastModeState"),
            fast_mode_disabled_reason=d.get("fastModeDisabledReason"),
            output_style=d.get("outputStyle"),
            output_styles=d.get("outputStyles"),
            output_style_live=d.get("outputStyleLive"),
            sandbox=d.get("sandbox"),
            sandbox_state=d.get("sandboxState"),
            sandbox_reason=d.get("sandboxReason"),
            remote_control=d.get("remoteControlOverride"),
            remote_control_url=d.get("remoteControlUrl"),
            remote_control_available=bool(d.get("remoteControlAvailable", False)),
            remote_control_unavailable_reason=d.get("remoteControlUnavailableReason"),
            launch_credential=d.get("launchCredential"),
            supported_effort_levels=d.get("supportedEffortLevels"),
            kind=d.get("kind"),
            owner_identity=d.get("ownerIdentity"),
            sub_agents=d.get("subAgents"),
            background_work=d.get("backgroundWork"),
        )


def is_assistant_kind(kind: str | None) -> bool:
    """The ONE comparison against ``ASSISTANT_KIND``, for the paths that hold a bare
    kind STRING rather than a record (``create_session``'s parameter, the queue params).
    Keeps the literal from being open-coded a second time (constitution VI)."""
    return kind == ASSISTANT_KIND


def is_assistant(rec) -> bool:
    """The ONE predicate for 'is this the AI-drawer session' — every loop that
    iterates sessions (autopilot, titles, summaries, suggestions, goal inference,
    auto-archive, capacity) routes through it. Duck-typed so fleet mirrors and DB rows
    qualify too."""
    return is_assistant_kind(getattr(rec, "kind", None))
