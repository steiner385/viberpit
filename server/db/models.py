"""SQLAlchemy 2.x async declarative models for ViberPit web (T026/T027).

App store: Session, AppSession, AuditEvent.
Secrets and tokens are never stored here.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer,
                        String, Text, UniqueConstraint, text)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import JSON


def _new_uuid() -> str:
    return str(uuid.uuid4())


def _utcnow() -> datetime:
    """Timezone-aware UTC now (avoids the deprecated naive datetime.utcnow)."""
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


# Session.status values that mean the session is no longer live: 'ended' (the
# process is gone) and 'archived' (cwd moved out, kept for review). Everything
# else — idle / in_progress / limited / etc — counts as an active session.
# Single source of truth: import this instead of re-inlining the string set.
INACTIVE_SESSION_STATUSES: frozenset[str] = frozenset({"ended", "archived"})

# Statuses that consume no RUNTIME capacity slot: a terminal row (ended/archived),
# a "queued" row (waiting FOR a slot — it holds none), and "complete".
#
# `complete` is here because the work is genuinely finished — the agent emitted the
# completion marker — and `_persist_status` releases the `claude` process on that
# transition, so the session is not holding a live driver either. Counting finished
# work against the cap made it starve queued work: on 2026-08-23 seven finished
# sessions held a cap of seven while ZERO sessions were mid-turn, and 15 queued jobs
# could never start. Six of the seven were permanently exempt from auto-archive
# (`manual-unarchive`), so the deadlock could not self-heal — an archive opt-out had
# silently become a permanent capacity leak.
#
# `done` is deliberately NOT here. It does NOT mean "the session finished": see
# server/sessions/status.derive_status — `done` is returned for ANY ended turn
# (turns_completed >= 1 with no turn active), i.e. after every ordinary prompt. A
# `done` session is a LIVE session between turns: it keeps its warm driver for the
# next prompt, so it holds a real slot and must be counted. `idle` is excluded for
# the same reason — alive and awaiting input.
#
# INVARIANT: a session holding a live driver must not be capacity-exempt. Resuming a
# `complete` session (ensure_driver) therefore transitions it back to `done`, so it
# re-enters the count instead of running as an uncapped ghost.
#
# A snoozed session is the one non-status exemption: snooze is an overlay, so a
# snoozed session that holds no process is exempt in _consumes_capacity_slot itself
# (and the snooze sweep releases an idle snoozed session's process to get it there).
#
# _ACTIVE_STATUSES in orchestrator.py is a separate allow-list counter with its own
# consumer (the deploy drain) and is intentionally not unified with this set.
#
# /info does NOT use it — it publishes SessionOrchestrator.owned_active_session_count(),
# which reads THIS set (via _consumes_capacity_slot) and additionally filters to rows the
# daemon owns. That matters because the fleet ranker drops a host on
# `active_sessions >= max_sessions`: this set is what keeps a finished session from
# holding a fleet slot. This comment used to name /info as an _ACTIVE_STATUSES consumer;
# it never was — /info published a raw len(_records), and the drift between the comment
# and the code is part of why the 2026-09-09 capacity outage read as intentional.
CAPACITY_EXEMPT_STATUSES: frozenset[str] = INACTIVE_SESSION_STATUSES | {"queued", "complete", "pending_approval"}

# Session.archived_by values written by an AUTOMATIC archive (vs a manual "user"
# archive). Only these are eligible for auto-unarchive by the Archive Audit — a human's
# manual archive is a deliberate decision the audit never second-guesses. NULL/unknown
# provenance is excluded too (an `.in_(...)` predicate never matches NULL). Single source
# of truth: import this instead of re-inlining the ("autopilot", "backlog-runner") set.
AUTO_ARCHIVE_PROVENANCE: frozenset[str] = frozenset({"autopilot", "backlog-runner", "completion"})

# Global cap on concurrently active sessions when AppSettings.max_active_sessions
# is NULL. See docs/superpowers/specs/2026-07-21-max-active-sessions-queue-design.md.
DEFAULT_MAX_ACTIVE_SESSIONS = 5


class Session(Base):
    """An active (or ended) native-agent session managed by ViberPit web."""

    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    name: Mapped[str] = mapped_column(String, nullable=False)
    account_name: Mapped[str] = mapped_column(String, nullable=False)
    # Native executable and its conversation/thread identifier. Both stay nullable
    # at the SQL layer so runtime reconciliation can add them to populated SQLite
    # and Postgres databases; init_db backfills every legacy row before use.
    engine: Mapped[str | None] = mapped_column(String, nullable=True)
    engine_session_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # Engine-native reasoning choice. None means the selected model's default.
    reasoning_effort: Mapped[str | None] = mapped_column(String, nullable=True)
    # working / idle / limited / ended
    status: Mapped[str] = mapped_column(String, nullable=False, default="idle")
    pid: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cwd: Mapped[str] = mapped_column(String, nullable=False)
    # GitHub repo (nameWithOwner, e.g. "owner/name") this session works on, or NULL
    # for a scratch / arbitrary-cwd session. Surfaced in the dashboard sessions list.
    repo: Mapped[str | None] = mapped_column(String, nullable=True)
    # The session's per-session worktree branch (e.g. viberpit/main-abcd; rows
    # written before the rebrand carry the legacy prefix and are NOT rewritten —
    # the branch itself exists under that name on the remote), used to join the
    # session to its GitHub PR by headRefName. NULL for detached/scratch
    # sessions. Nullable so init_db backfills it without a migration.
    branch: Mapped[str | None] = mapped_column(String, nullable=True)
    # Feature branches this session has authored (for multi-PR badges). JSON list,
    # nullable so init_db backfills it on existing rows without a migration.
    authored_branches: Mapped[list | None] = mapped_column(JSON, nullable=True, default=None)
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    permission_mode: Mapped[str] = mapped_column(String, nullable=False, default="interactive")
    # True while the name is auto-derived (Claude title / first prompt); a manual
    # rename pins this False so auto-naming never overwrites a user-chosen name.
    name_is_auto: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # True when this session was adopted from an untracked live process and resumed
    # in the original cwd — a documented exception to the worktree-isolation guarantee.
    # Nullable so init_db backfills it on the dev SQLite DB without a migration.
    adopted_in_place: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    tool_allowlist: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # Per-sub-agent summary [{agentId, parentAgentId, agentType, description, status}],
    # refreshed from the transcript on status changes. Nullable so init_db backfills
    # it on the dev SQLite DB without a migration.
    sub_agents: Mapped[list | None] = mapped_column(JSON, nullable=True, default=None)
    # Live per-session MCP toggles {server_key: enabled}; layered over repo rules + defaults.
    mcp_overrides: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    # Per-tool MCP overrides for this session (D-16b): ``{server: {tool: enabled}}``. Wins
    # over ``mcp_server_scope.tool_defaults``; applied live as flag-layer deny rules.
    mcp_tool_overrides: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    # Open background work snapshot ({items, wakeup, wakeupAt}) behind a "Waiting…"
    # session — background shells / Monitors / Codex terminals and the armed wakeup —
    # refreshed at turn end (#2635). Nullable so init_db backfills it; none_as_null so
    # clearing persists SQL NULL.
    background_work: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True), nullable=True, default=None)
    # Open background tasks (Monitors / backgrounded Bash|Task) snapshotted at deploy
    # drain so the daemon can relaunch them after the restart that reaps them. JSON list
    # of {tool_use_id, kind, name, input, description}; NULL = nothing pending. Nullable
    # so init_db backfills it on the dev SQLite DB without a migration. none_as_null=True
    # so clearing it via None persists SQL NULL — not the JSON literal text 'null', which
    # would defeat the rearm query's `pending_rearm IS NOT NULL` filter.
    pending_rearm: Mapped[list | None] = mapped_column(
        JSON(none_as_null=True), nullable=True, default=None)
    # The in-flight foreground prompt snapshotted at deploy drain, persisted ONLY when
    # the turn had produced no durable output yet (so re-sending it after the restart
    # cannot duplicate destructive work). NULL = nothing to re-send. Nullable so init_db
    # backfills it on the dev SQLite DB without a migration.
    pending_prompt: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # The verbatim first prompt the session was created with (sent at spawn for every
    # origin — see _spawn_session) — persisted so completion
    # judgment / archive audit need not read transcript files. Nullable so init_db
    # backfills on the dev SQLite DB without a migration.
    initial_prompt: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Persisted model for this session (alias like "opus"/"sonnet" or a pinned id
    # like "claude-haiku-4-5"). NULL = account/binary default. Nullable so init_db
    # backfills on the dev SQLite DB without a migration.
    model: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Model-approval gate. When a gated model (see model_policy) is requested, the
    # requested model is parked here pending human approval — for a launch-time hold
    # the row's status is "pending_approval" (capacity-exempt, no driver); for a
    # running session it stays live on its current `model` while `pending_model`
    # holds the requested switch. All nullable so init_db backfills without a hand
    # migration on both dialects.
    pending_model: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    pending_model_requested_by: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    pending_model_requested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    # Why the requester wants this model — free text from a session's own
    # <!-- viberpit:model=… reason="…" --> marker. Shown on the approval card.
    pending_model_reason: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Active /goal condition for this session (the built-in Claude Code goal feature).
    # NULL = no active goal. Nullable so init_db backfills on dev SQLite without a migration.
    active_goal: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # LLM-inferred session goal (the middle tier of effective_goal): a one-line statement
    # of what the session is driving toward, refreshed by the goal-inference sweep.
    # NULL until first inferred. Nullable so init_db backfills without a migration.
    inferred_goal: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Per-session autopilot opt-out. NULL/False = governed by autopilot; True = pinned to
    # manual. Nullable so init_db backfills on dev SQLite without a migration.
    autopilot_paused: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    # Per-session PR auto-fix opt-out (D-14). NULL/False = PR Doctor may fix this
    # session's PRs; True = it skips them (notifications still fire). Independent of
    # autopilot_paused. Read from the row by _pr_doctor_step, which can meet a PR whose
    # session has no live record. Nullable so init_db backfills without a migration.
    pr_autofix_paused: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    # Sticky auto-archive opt-out. NULL = eligible for auto-archive; a reason string
    # ("manual-unarchive") = a human unarchived this session, so autopilot and the
    # backlog-runner must NEVER auto-archive it again (only archiving is blocked — other
    # autopilot help continues). Nullable so init_db backfills without a migration.
    auto_archive_opt_out_reason: Mapped[str | None] = mapped_column(
        String, nullable=True, default=None)
    # Per-session veto of the restart auto-resume (spec 002 FR-306): True = a restart
    # leaves this session on its interrupted banner instead of nudging it. NULL/False =
    # resume as usual. Nullable so init_db backfills without a migration.
    auto_resume_opt_out: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True, default=None)
    # Durable record that a session resolved it will NOT open a PR — it finished
    # without one ("not-needed"), cancelled the PR work ("cancelled"), or parked the
    # issue on a decision proposal ("awaiting-decision", spec 2026-09-18 §6). The
    # vocabulary is `server/sessions/completion.py:NO_PR_RESOLUTIONS`.
    # None = unresolved (default). Reason token may carry ": detail" for audit.
    # Source distinguishes the deterministic marker from the probabilistic classifier.
    pr_resolution: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    pr_resolution_source: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Why a queued session never started (#947): ``{reason, transient, attempt,
    # message}`` from ``server/sessions/spawn_failure.py``, written when the queue
    # drain ends it. NULL for every session that started. The full history is in
    # ``session_events`` (kind ``spawn_failed``); this is the card's one-line answer.
    last_spawn_failure: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    # The one-sentence `note` the session passed to `mark_no_pr` alongside that
    # resolution — its own account of WHY there is no PR. NULL when it gave none, or
    # when the resolution arrived by marker/classifier (neither carries a note).
    # Written with pr_resolution and under the same first-write-wins guard, so the
    # pair always describes the same turn. Read back by session id: the Backlog
    # Runner settles an ended investigation from it (spec 2026-09-18 §5). Nullable so
    # init_db backfills without a migration.
    pr_resolution_note: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # The one sentence the session passed to `hand_back(reason)` — WHAT it needs from
    # the user (#2321). Written by _persist_status with the `handed_back` status and
    # cleared on every other status, so it always describes the CURRENT hand-back
    # rather than stranding a stale ask on a session that has since resumed. Lets the
    # card show the ask without the user opening the session; before this, the reason
    # existed only in an audit row and a log line. Nullable so init_db backfills it on
    # existing rows without a migration.
    hand_back_reason: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # The suspected-complete overlay on a handed-back session: the completion bar's
    # own reason ("PR #N open with auto-merge armed") when the session's hand_back
    # reason asked for nothing and a merged/armed PR says the objective is met.
    # Written by _judge_suspected_complete, cleared on every status write like
    # hand_back_reason, and by the user's "Not done" (dismiss_suspected_complete).
    # Never acted on automatically — it is the card's "likely complete" hint and the
    # user's one-tap confirm. Nullable so init_db backfills it on both dialects.
    suspected_complete_reason: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Provenance of the LAST archive: "user" | "autopilot" | "backlog-runner". Lets
    # unarchive detect that an AUTO archive was just reversed (→ a learning heuristic).
    # Cleared on unarchive. Nullable so init_db backfills without a migration.
    archived_by: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # UTC time this session was archived (set in archive_session). NULL for rows
    # archived before this column existed and for never-archived sessions. Nullable
    # so init_db backfills it on existing rows without a migration.
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    # Absolute archive ROOT the cwd was moved into, captured at archive time. unarchive()
    # must resolve through this and never through the *current* archive home: archive_home
    # is a placement setting (which disk), while being archived is a lifecycle fact about
    # the session. Fusing the two meant that moving VIBERPIT_ARCHIVE_HOME to another disk
    # retroactively pointed every past archive at a path it had never been written to, and
    # unarchive silently restored an empty tree. NULL = archived before this column existed
    # (resolve via the legacy fallback) or never archived. Nullable so init_db backfills
    # without a migration.
    archive_root: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Fleet host that ran this session, stamped at creation by the dispatcher. NULL
    # for sessions created before the fleet existed. Never inferred at read time:
    # the host a session ran on is a fact about that session, not about current
    # config — the same mistake archive_root exists to prevent.
    host: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Where this session's GUI renders: "native" (the runner host's real X display)
    # or "virtual" (a pooled Xvfb display). Decided once at spawn from
    # the requesting client's locality and honoured on every rehydrate. NULL = created
    # before this column existed → treated as virtual. Nullable so init_db backfills
    # without a migration. Design: docs/superpowers/specs/2026-09-06-native-display-routing-design.md
    display_mode: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Move to host (D-17, server/sessions/session_move.py). ``moving_to`` is the
    # target host while a move saga is in flight — the compare-and-set claim, NULL in
    # every terminal state but ``failed`` (then the reconcile owns it); ``move_started_at``
    # is when it was claimed — NULL on a claim the saga abandoned — so a saga that died
    # with its edge is reconciled once stale, and an abandoned one at once. ``moved_from`` / ``moved_at`` record
    # the last completed restamp. All naive UTC via db_utc_now, all nullable so init_db
    # reconcile adds them on both dialects (migration 0106 is the record).
    moving_to: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    move_started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    moved_from: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    moved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    # Import-complete evidence for the crash reconcile: the target host writes its name
    # here once its driver started on the moved session (transcript verified). A
    # directory on the target is NOT that evidence — a half-finished import has one.
    move_imported_by: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # The in-flight move's manifest (bundle + transcript marker), written by the edge
    # after export, so a reconcile after an edge restart can verify a holder's
    # transcript and handle the WIP commit exactly. Cleared with the claim.
    move_manifest: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True), nullable=True, default=None)
    # Dead-host adoption (spec 002 FR-201..FR-205, server/sessions/adoption.py): the
    # host this row was adopted OFF, set by the primary's adoption pass in the same
    # UPDATE that restamps ``host`` to the new owner, and cleared by that owner once it
    # has taken the session (resumed, fresh-started, queued, or deferred). While set, the
    # row is "adopted, not yet picked up" — the new host's pickup tick looks for exactly
    # this. ``moved_from``/``moved_at`` keep the durable history; this is the pending
    # marker. Nullable so init_db reconcile adds it on both dialects (migration 0122).
    adopted_from: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Why a session the locality rule would have made "native" was routed to "virtual"
    # (NativeDisplay.unavailable_reason(), or "native_disabled" when this host has no
    # native display). NULL = no fallback happened. Nullable so init_db backfills it.
    display_fallback_reason: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # The fleet host whose desktop a display_mode == "remote" session renders on. NULL otherwise.
    display_target_host: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Snapshot of the decision features at AUTO-archive time ({repo, goal, goal_source,
    # pr_state, reason}); copied into an `archive_reversed` autopilot event on unarchive so
    # the auto-archive algorithm can learn which sessions it wrongly archived. none_as_null
    # so clearing via None persists SQL NULL. Nullable so init_db backfills without a migration.
    archive_context: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True), nullable=True, default=None)
    # Session snooze, an overlay on any status: {at, until, reason, by} (see
    # server/sessions/snooze.py), NULL = awake. none_as_null so a wake persists SQL NULL.
    snooze: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True), nullable=True, default=None)
    # True once the user manually pinned the account: usage-ceiling rotation skips
    # the session (it goes 'limited' at the ceiling instead). Hard 401/429 recovery
    # still rotates and clears the pin. Nullable for the same backfill reason.
    account_pinned: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    # True only when a person launched it (POST /api/sessions or a fork by a human_sender);
    # the positive marker Claude in Chrome eligibility requires. NULL = not human-launched.
    launched_by_human: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    # Why the session is parked + the earliest known usage reset (naive UTC), written
    # by _persist_status alongside `needs_attention`/`limited` and cleared on any other
    # status. Lets the dashboard say "waiting for capacity · retries 12:10" instead of
    # a bare "Turn failed". Nullable so reconcile ALTER-ADDs them on both dialects.
    paused_reason: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    paused_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    # Provenance: the automation id that spawned this session (NULL = human-created),
    # and what it was spawned for (e.g. "owner/name#412"). Nullable so init_db backfills
    # on the dev SQLite DB without a migration. See server/automations/.
    origin: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    origin_ref: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Provenance (assist): the automation id that has acted on this HUMAN-created
    # session (e.g. "autopilot" after its first successful nudge/approval). Distinct
    # from `origin` (spawned-by). NULL = never assisted. Nullable for init_db backfill.
    assisted_by: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Lineage (child-session spec §4.1): the session whose `dispatch_session` tool call
    # created this one. NULL = a root session (every human-created one, every row that
    # predates the feature). Nullable so init_db's reconcile adds it on both dialects.
    parent_session_id: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # The child status most recently reported to the parent as a
    # <child-session-notification> — the idempotency guard for that notice across
    # repeated status persists and daemon restarts. NULL = never reported.
    parent_notified_status: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Fork from here (D-8): a fork child that has not yet reported its own engine
    # session id resumes the SOURCE's (fork_source_engine_session_id) as a fork cut at
    # transcript uuid fork_resume_at — durable so a daemon restart before the child's
    # first turn still forks. Both cleared with the UPDATE that writes the child's own
    # engine_session_id. NULL = not a pending fork. Nullable for init_db's reconcile.
    fork_source_engine_session_id: Mapped[str | None] = mapped_column(
        String, nullable=True, default=None)
    fork_resume_at: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Made by Fork from here (D-8): its driver never starts under a live automation
    # operation of its ancestors. NULL = not a fork. Nullable for init_db's reconcile.
    is_fork: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.utcnow)
    # Generic row-write time: bumped on EVERY update (status, sub-agents, branch, name,
    # model, pin…). Used as the archived-sessions list's "archived at" only as a legacy
    # fallback, when `archived_at` is NULL — NOT the "active … ago" label, which would
    # otherwise reset on every incidental write.
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow
    )
    # Time the most recent turn handed output back to the user (see ACTIVITY_STATUSES).
    # Drives the dashboard's "active … ago" label. Advanced ONLY on a response, never by
    # incidental row writes — so it stays meaningful. Nullable so init_db backfills on the
    # dev SQLite DB without a migration; NULL = no turn yet → label falls back to created_at.
    last_turn_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    # Last EXACT context-window occupancy from the SDK (the `/context` data), refreshed
    # each turn. Replayed on attach so a reloaded/idle session shows real remaining context
    # rather than the per-call approximation (which guesses the window from the model id and
    # reads 0% for a 1M opus session whose API-stripped id lacks the `[1m]` marker). NULL =
    # no turn has reported usage yet. Nullable so init_db backfills on dev SQLite without a migration.
    context_used_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    context_max_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    # Last-known slash-command catalog (JSON list of wire dicts), cached whenever the
    # session is live. Replayed on attach so a DETACHED session — whose lazy-view path
    # never resumes a driver (the source of get_server_info) — still populates the
    # composer's command palette instead of an empty autocomplete. NULL until the
    # session has been live once. Nullable so init_db backfills on dev SQLite w/o a migration.
    command_catalog: Mapped[list | None] = mapped_column(JSON, nullable=True, default=None)
    # The CLI's loaded memory files (D-13), ``[{path, type, tokens}]`` in load order,
    # from the last context reading. Replayed on attach and the allowlist of the
    # memory-file viewer, so it must survive a daemon restart. NULL until a Claude turn
    # reports it. Nullable so init_db's reconcile adds it on both dialects.
    memory_files: Mapped[list | None] = mapped_column(JSON, nullable=True, default=None)
    # Fast mode (D-14): the session's choice, applied at spawn through the ``--settings``
    # JSON and live through ``apply_flag_settings``. NULL/False = off (the default);
    # cleared when the session moves to a model without fast mode. Nullable so
    # init_db's reconcile adds it on both dialects.
    fast_mode: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    # Remote Control: the session's override (NULL = follow
    # ``AppSettings.remote_control_default``), and the claude.ai URL the last enable
    # returned (cleared on disable; each spawn opens a fresh bridge and overwrites it).
    # Nullable so init_db's reconcile adds them on both dialects.
    remote_control: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    remote_control_url: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # What the session's CLI last launched with (``account_auth.LAUNCH_*``: slot | setup |
    # envelope | cfg | copilot), written by the OWNING host at each spawn. The primary reads
    # it for its mirror of a runner's session (``live_session_owns_slot_family``) — a
    # runner's Remote Control session holds only an access token, so it must not pin the
    # authority off refreshing the slot. NULL = unrecorded (counts as owning). Nullable so
    # init_db's reconcile adds it on both dialects.
    launch_credential: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Output style (D-16a): the session's chosen CLI output style, applied at spawn
    # through the ``--settings`` JSON and live through ``apply_flag_settings``. NULL =
    # use ``AppSettings.default_output_style``. Nullable so reconcile adds it.
    output_style: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Sandbox (D-23): the session's setting, recorded at its first spawn (the effective
    # value: the app default then). NULL = a row spawned before D-23, read as off. Applied
    # at every spawn through the ``--settings`` JSON; changed only by the person-gated
    # toggle, which respawns. Nullable so reconcile adds it.
    sandbox: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    # The last sandbox verification of this session's CLI (``get_sandbox_dialog``):
    # ``pending`` | ``active`` | ``failed``, and the failure's reason. Nullable for reconcile.
    sandbox_state: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    sandbox_reason: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # The person who typed an app command (`/plan`, `/fast` …) as this session's initial
    # prompt (D-16a): the proof a rehydrate needs to re-park it, and who it runs as. NULL
    # = no such command, or a non-human creator (it is never run). Nullable for reconcile.
    initial_command_identity: Mapped[str | None] = mapped_column(String, nullable=True,
                                                                 default=None)
    # Session kind. "assistant" = the AI-drawer meta-assistant (spec
    # docs/superpowers/specs/2026-09-04-ai-assistant-design.md §4.1): hidden from the
    # session list, capacity-exempt, tool-restricted. NULL = a normal coding session.
    # Nullable so init_db backfills on both dialects without a migration.
    kind: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Identity that owns an assistant thread (the idempotency key for
    # POST /api/assistant/session). NULL for coding sessions. Nullable for backfill.
    owner_identity: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Host platform this session must run on ("windows" for `env: windows` work). NULL =
    # no requirement (Linux). Nullable so init_db backfills on both dialects.
    platform: Mapped[str | None] = mapped_column(String(16), nullable=True, default=None)


class AppSession(Base):
    """Server-side login/identity session (signed cookie → row lookup)."""

    __tablename__ = "app_sessions"
    # Composite partial index for the auth-reuse hot path: every cookie-less request
    # (API polls, WS upgrades) runs SELECT … WHERE identity=? AND revoked_at IS NULL
    # AND expires_at>? ORDER BY created_at DESC LIMIT 1.  The old single-column
    # ix_app_sessions_identity had near-zero selectivity (42k rows, ~4 identities),
    # so Postgres seq-scanned on every call.  This index descends straight to the one
    # live row without touching revoked/expired history. (#830)
    # NOTE: on a live Postgres DB this MUST be created with CREATE INDEX CONCURRENTLY
    # (see migration 0010_app_sessions_composite_index) — it cannot self-apply.
    __table_args__ = (
        Index(
            "ix_app_sessions_identity_created_at",
            "identity",
            text("created_at DESC"),
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    # Verified Tailscale identity string (e.g. user@example.com).
    identity: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # NULL means "full" (every row minted before kiosk scoping). "display" is a read-only
    # wall-display principal minted by the kiosk exchange (server/api/kiosk.py); its
    # `token_id` names the AssistantToken whose revocation/expiry ends the session.
    scope: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    token_id: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # How the session was established (#1410): NULL ⇒ "tailscale" (ambient identity,
    # re-verified on every request — the cookie is bookkeeping); "passkey" ⇒ the signed
    # cookie IS the authenticator, bound by `credential_id` to the WebAuthnCredential
    # that minted it, and subject to the idle timeout through `last_seen_at`.
    auth_method: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    credential_id: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)


class WebAuthnCredential(Base):
    """A registered passkey (#1410, server/auth/webauthn.py). Public key only — nothing
    secret is at rest. `identity` is the same string the tailnet path produces, so
    VIBERPIT_TAILNET_ALLOWLIST governs both. Binary values are stored base64url."""

    __tablename__ = "webauthn_credentials"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    identity: Mapped[str] = mapped_column(String, nullable=False, index=True)
    credential_id: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    public_key: Mapped[str] = mapped_column(String, nullable=False)
    sign_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    transports: Mapped[list | None] = mapped_column(JSON, nullable=True, default=None)
    label: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)


class AuditEvent(Base):
    """Write-only security audit log. detail must never contain token material."""

    __tablename__ = "audit_events"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.utcnow)
    # e.g. auth.ok / auth.deny / account.add / session.create / ...
    type: Mapped[str] = mapped_column(String, nullable=False)
    identity: Mapped[str] = mapped_column(String, nullable=False)
    detail: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Actor channel: "assistant" when the request carried the assistant bearer token
    # (the AI drawer acting on the user's behalf); NULL = the user directly.
    via: Mapped[str | None] = mapped_column(String, nullable=True, default=None)


class AssistantToken(Base):
    """A user-scoped external bearer token (`ccas2:`, v2 spec §5/§7, Pack O/X, Task 9.5).

    Unlike the loopback-only `ccas1:` assistant token, this is minted from the browser
    for use by an external client (e.g. `ccswitch mcp`) reaching the edge over the
    tailnet. Only a hash of the signed token is stored — the token itself is shown once
    at mint time and never persisted — so this table stays consistent with the module
    docstring's "secrets and tokens are never stored here" even though it is, in effect,
    a revocation list keyed by token identity.
    """

    __tablename__ = "assistant_tokens"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    identity: Mapped[str] = mapped_column(String, nullable=False)
    scope: Mapped[str] = mapped_column(String, nullable=False)  # "read" | "act" | "display" | "device"
    token_hash: Mapped[str] = mapped_column(String, nullable=False)  # sha256 hex digest
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None)
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None)
    label: Mapped[str | None] = mapped_column(String, nullable=True, default=None)


class PushSubscription(Base):
    """A browser Web Push subscription. endpoint is the natural unique key."""

    __tablename__ = "push_subscriptions"

    endpoint: Mapped[str] = mapped_column(String, primary_key=True)
    p256dh: Mapped[str] = mapped_column(String, nullable=False)
    auth: Mapped[str] = mapped_column(String, nullable=False)
    # Nullable so init_db backfills existing rows without a migration.
    identity: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[str | None] = mapped_column(String, nullable=True)
    # The `device`-scope token (AssistantToken.id) that made this subscription, or NULL
    # for a browser. Revoking that token deletes its rows (Android plan 2, Task 2).
    device_token_id: Mapped[str | None] = mapped_column(String, nullable=True)


class Attachment(Base):
    """An image uploaded by a user and attached to a prompt.

    The DB row ``id`` (UUID) is the public API handle (``/api/attachments/{id}``).
    On disk the bytes live at ``attachments_dir()/{sha256}.{ext}`` — content-addressed,
    so re-uploading identical bytes reuses the existing file (dedup). Multiple rows may
    therefore reference the same on-disk file; deletion must be reference-aware.
    """

    __tablename__ = "attachments"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    # Bound to a session+turn on send; NULL while still an unbound (orphan) upload.
    session_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    turn_id: Mapped[str | None] = mapped_column(String, nullable=True)
    media_type: Mapped[str] = mapped_column(String, nullable=False)
    filename: Mapped[str] = mapped_column(String, nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    # sha256 of the bytes — content-addressed on-disk filename + dedup key.
    sha256: Mapped[str] = mapped_column(String, nullable=False, index=True)
    uploaded_by: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class MergeQueueObservation(Base):
    """One row per PR per poll snapshot for the merge-train widget (M-Track-10).

    All non-key columns are NULLABLE so init_db backfills them on existing dev
    DBs without a migration. The store groups rows by captured_at to reconstruct
    Observation objects for the pure derivation in merge_train.py.
    """

    __tablename__ = "merge_queue_observations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # repo/captured_at are always written (never null); the columns stay
    # nullable=True so init_db backfills existing dev DBs without a migration, but the
    # Python attributes are typed non-optional since the store never reads a null there.
    # pr_number IS nullable in earnest: a NULL row is the empty-queue sentinel —
    # it pins an observation's captured_at while contributing no queue entry.
    repo: Mapped[str] = mapped_column(String, nullable=True, index=True)
    # BigInteger: epoch seconds. The live max is already 83% of the int32
    # ceiling (2038-01-19) — Integer would hard-fail inserts on Postgres well
    # before then.
    captured_at: Mapped[int] = mapped_column(BigInteger, nullable=True, index=True)
    pr_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    position: Mapped[int | None] = mapped_column(Integer, nullable=True)
    state: Mapped[str | None] = mapped_column(String, nullable=True)
    enqueued_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    batch_head_oid: Mapped[str | None] = mapped_column(String, nullable=True)
    group_checks: Mapped[str | None] = mapped_column(String, nullable=True)
    checks_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    checks_done: Mapped[int | None] = mapped_column(Integer, nullable=True)
    eta_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)


class DataBackfill(Base):
    """Durable marker for a ONE-SHOT startup data backfill (``server.db.init_db``).

    Production never runs Alembic, so a data change that must reach the live DB runs
    on the startup path. One that must never repeat (e.g. ``_backfill_app_authors``,
    where a re-run is a security hole) writes its row here in the same transaction as
    its UPDATE and skips forever once the row exists."""

    __tablename__ = "data_backfills"

    name: Mapped[str] = mapped_column(String, primary_key=True)
    applied_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)


class AppSettings(Base):
    """Single-row application settings (singleton id='singleton')."""

    __tablename__ = "app_settings"

    id: Mapped[str] = mapped_column(String, primary_key=True, default="singleton")
    default_permission_mode: Mapped[str] = mapped_column(String, nullable=False, default="interactive")
    thinking_collapsed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    repo_root: Mapped[str | None] = mapped_column(String, nullable=True)
    # Prefix new session and fork branches are created under (D-22). NULL = the built-in
    # ``brand.BRANCH_PREFIX``. Validated on PUT (server/sessions/branch_prefix.py); it
    # never gates deletion — recorded ownership does. Nullable for backfill.
    branch_prefix: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    default_tool_detail: Mapped[str | None] = mapped_column(String, nullable=True)
    compaction_ewma_ms: Mapped[float | None] = mapped_column(Float, nullable=True, default=None)
    compaction_samples: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    # Quiet-hours window for notifications (#602), "HH:MM" local. Both NULL = no
    # quiet hours. A window with end <= start wraps midnight. Rules flagged
    # ``critical`` bypass it. Nullable so init_db backfills without a migration.
    quiet_hours_start: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    quiet_hours_end: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # IANA zone (e.g. "America/New_York") the start/end above are local to (#2562: they
    # were entered as local HH:MM but evaluated against bare UTC). NULL = UTC, the
    # documented fallback. Nullable so init_db backfills it without a migration.
    quiet_hours_timezone: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Cap on retained archived sessions: when the archived count exceeds this, the
    # oldest are permanently purged (on archive + a periodic sweep). NULL = unlimited
    # (the default). Nullable so init_db backfills it without a migration.
    max_archived_sessions: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    # Override directory for archived session working directories.
    # None = use VIBERPIT_ARCHIVE_HOME env var or $VIBERPIT_HOME/archive.
    # Nullable so init_db backfills it without a migration.
    archive_home: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Global cap on concurrently active sessions; overflow spawns queue.
    # NULL = DEFAULT_MAX_ACTIVE_SESSIONS. Nullable so init_db backfills it
    # without a migration.
    max_active_sessions: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    # App-wide kill switch for completion auto-archive. NULL/True = auto-archive
    # completed sessions (the default); False disables it globally, so a completed
    # session lingers exactly like a per-session manual opt-out. Nullable (three-state:
    # NULL means "unset → default enabled") so init_db backfills it without a migration.
    auto_archive_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    # Per-install model-approval action: "require_approval" | "block" | "allow" | NULL
    # (NULL = fall back to VIBERPIT_MODEL_APPROVAL_ACTION). See
    # server/sessions/model_policy.VALID_ACTIONS — the one definition of the set.
    # Both nullable so init_db backfills them without a migration on both dialects.
    model_approval_action: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    model_approval_denylist: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # AI assistant (spec 2026-09-04-ai-assistant-design §4.11). NULL = fall through to
    # VIBERPIT_ASSISTANT_ENABLED / VIBERPIT_ASSISTANT_MODEL. Nullable for backfill.
    assistant_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    assistant_model: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Operator-tier assistant tools (v2 spec §5/§7, decision B1). NULL = fall through to
    # VIBERPIT_ASSISTANT_OPERATOR_TOOLS, which defaults false. Nullable for backfill.
    assistant_operator_tools: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    # The output style a coding session spawns with when it has none of its own (D-16a).
    # NULL = the CLI's own ``default``. Nullable for backfill.
    default_output_style: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Whether new Claude sessions spawn in the sandbox (D-23). NULL = off. Recorded on
    # each session at its first spawn, so changing it never changes a running session.
    sandbox_default: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    # Whether Claude sessions also appear in the Claude web / desktop / mobile apps
    # (Remote Control). NULL = on. A session's own override (``Session.remote_control``)
    # wins. Nullable for backfill.
    remote_control_default: Mapped[bool | None] = mapped_column(Boolean, nullable=True,
                                                                default=None)
    # The owner's confirmed plugin marketplaces (D-16c, D1): a JSON object {name:
    # normalized source} (server/library/curated.py). NULL = none confirmed. Nullable
    # for backfill.
    curated_marketplaces: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # The operator's names for Remote Control machine ids ViberPit does not run on: a JSON
    # object {machine_id: label} (server/remote_sessions/machines.py). NULL = none.
    # Nullable for backfill.
    remote_machine_labels: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True), nullable=True, default=None)

    # Claude in Chrome: the browser a session is routed to by default (Settings). Device id,
    # owning account and a human label; all NULL = no preference. Nullable so init_db backfills.
    preferred_browser_device_id: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    preferred_browser_account: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    preferred_browser_label: Mapped[str | None] = mapped_column(String, nullable=True, default=None)


class SessionQueue(Base):
    """Ordering + deferred spawn parameters for status='queued' sessions.

    One row per queued session; deleted when the session starts, is cancelled,
    or fails to start. `params` holds the create_session kwargs that the
    sessions row does not (cols, rows, attachment_ids, identity, requested
    branch/cwd/account) — worktree and account rotation are decided at DEQUEUE.

    Losing this row is NOT fatal to the session (#1100): a `queued` sessions row
    with no entry here is reconciled by
    ``SessionOrchestrator._reconcile_orphan_queued``, which rebuilds a params blob
    from the sessions row via ``_spawn_kwargs_from_row`` and re-enqueues whenever the
    row still proves its turn one never ran. Only the fields listed above are
    genuinely lost. Every path that deletes an entry must persist the session's new
    status FIRST, or a crash in between manufactures an orphan that replay cannot
    tell apart from a legitimately stranded one.
    """

    __tablename__ = "session_queue"

    session_id: Mapped[str] = mapped_column(
        String, ForeignKey("sessions.id"), primary_key=True)
    # default=0 exists only for the SQLite column-add reconcile path (schema
    # coverage guard); enqueue() always assigns the real back-of-queue value.
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    enqueued_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    params: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class NotificationChannel(Base):
    """A user-defined delivery channel for notifications (#602). v1 kind is
    'webhook' — a POST to a user-supplied URL (covers ntfy/Slack/Discord).
    Server-side delivery avoids the prod insecure-context constraint entirely.
    'assistant' (#1210 Pack N) delivers into the assistant drawer for the
    identity whose watch created the routing rule, instead of an outbound URL."""

    __tablename__ = "notification_channel"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    name: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False, default="webhook")
    url: Mapped[str] = mapped_column(String, nullable=False)
    # Optional ntfy/Slack-style headers (e.g. {"Title": "...", "Priority": "high"}).
    headers: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # timezone=True because these default to _utcnow(), which is AWARE. asyncpg rejects
    # an aware datetime bound to `timestamp without time zone` — on SELECT comparisons as
    # well as INSERT. The reverse (naive value into a tz-aware column) is accepted and
    # treated as UTC, so widening is strictly safe: it removes failures and adds none.
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class NotificationRule(Base):
    """One routing rule (#602): match an event class + optional scope → an action.

    Rules are evaluated in ascending ``priority`` (then created_at); the FIRST
    enabled rule that matches decides the action. event_class '*' matches any."""

    __tablename__ = "notification_rule"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # needs_input | session_ended | automation_error | automation_warn | pr_broke | pr_merged
    # | account_limited | deploy_failed | decision_needed | *
    event_class: Mapped[str] = mapped_column(String, nullable=False, default="*")
    scope_repo: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    scope_account: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    scope_automation: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # A `kind="session"` watch's target (#1354): scopes a `session_ended` rule to one
    # session id, same shape as the other scope_* columns. Nullable — plain #602 rules
    # and every other watch kind never set it.
    scope_session_id: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    action: Mapped[str] = mapped_column(String, nullable=False, default="push")  # push|channel|ignore
    channel_id: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # When true this rule's delivery ignores quiet hours (critical bypass).
    critical: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    # Assistant watches (#1210 Pack N): a one-shot rule disables itself after it
    # fires once; owner_session_id scopes it to the assistant session that
    # created it (for listing/deleting a caller's own watches); expires_at is
    # the watch's TTL — select_rule skips a rule once now() passes it. All
    # nullable: plain #602 routing rules never set them.
    once: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    owner_session_id: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None)


class AssistantNotice(Base):
    """A fired assistant watch's notice (#3183), kept until the person has seen it.

    The drawer event alone was lossy: with no client attached it went to zero
    subscribers, and the old in-memory fallback died with every daemon restart. The
    row is the delivery; ``read_at`` NULL = unread (nav badge, replay on attach)."""

    __tablename__ = "assistant_notices"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    identity: Mapped[str] = mapped_column(String, nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String, nullable=False, default="")
    title: Mapped[str] = mapped_column(String, nullable=False, default="")
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    url: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    watch_id: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.utcnow)
    read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)


class SessionRewind(Base):
    """One rewind of a session to an earlier prompt (D-9), and what undoing it needs.

    ``jsonl_len`` is the transcript's byte length just before ``rewind_conversation``
    (which only appends), so undo truncates back to it; ``backup_dir`` is the undo
    backup of the files the rewind restored, on the session's host (NULL for a
    conversation-only rewind). Only a session's latest rewind is undoable, and only
    until its next prompt: ``expired_at`` is stamped then (and on archive), and
    ``undone_at`` once undone; either one ends it and drops the backup."""

    __tablename__ = "session_rewinds"

    id: Mapped[str] = mapped_column(String, primary_key=True)   # the rewindId
    session_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    to_prompt_uuid: Mapped[str | None] = mapped_column(String, nullable=True)
    to_turn_id: Mapped[str | None] = mapped_column(String, nullable=True)
    jsonl_path: Mapped[str | None] = mapped_column(String, nullable=True)
    jsonl_len: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    backup_dir: Mapped[str | None] = mapped_column(String, nullable=True)
    files_restored: Mapped[list | None] = mapped_column(JSON, nullable=True)
    #: The cut prompt's text (the composer prefill), returned to a retried request.
    prefill: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: The host that ran the rewind and holds its backup; only it can undo.
    host: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                 default=datetime.utcnow)
    undone_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expired_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class SessionBranch(Base):
    """A branch ViberPit created, recorded so a ``git branch -D`` can require proof of
    ownership rather than a name match (D-22, ``server/sessions/branch_ownership.py``).

    Scoped by ``(host, clone)``: clones are per host while the DB is shared, so a record
    on one host never vouches for a same-named branch in another clone. ``clone`` is the
    realpath of the clone's toplevel (the common git dir's parent). ``session_id`` has no
    FK on purpose: the record must outlive a hard-deleted session row for as long as the
    branch exists. ``source`` is ``create | fork | import | backfill``. ``created_at`` is
    naive UTC, written from ``db_utc_now()`` (server/db/clock.py)."""

    __tablename__ = "session_branches"
    __table_args__ = (
        UniqueConstraint("host", "clone", "branch",
                         name="uq_session_branches_host_clone_branch"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    session_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    host: Mapped[str] = mapped_column(String, nullable=False)
    clone: Mapped[str] = mapped_column(String, nullable=False)
    branch: Mapped[str] = mapped_column(String, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class SessionEvent(Base):
    """One entry in a session's append-only lifecycle timeline (spec 002 FR-301, #947).

    Provenance a user would otherwise have to reconstruct from logs: why a queued
    session never started, that it was auto-archived, and so on. Kinds are the
    vocabulary in ``server/sessions/provenance.py``; ``detail`` is a small JSON
    object whose shape is per kind. ``session_id`` has no FK on purpose (house
    pattern, as ``session_rewinds``): the timeline must never block a session
    delete, and a delete must never fail because of it (#895). ``ts`` is naive UTC
    from ``db_utc_now()`` (server/db/clock.py)."""

    __tablename__ = "session_events"
    __table_args__ = (Index("ix_session_events_session_ts", "session_id", "ts"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    session_id: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    ts: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    detail: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)


class SessionHold(Base):
    """A pending permission / AskUserQuestion / plan approval, durable (spec 002
    FR-305, #947).

    The live ask is an in-memory rendezvous (``PermissionRegistry`` /
    ``QuestionRegistry``) that a restart destroys; this row is what survives so
    the next boot can say WHAT was being asked (``provenance.HOLD_LOST``). Opened
    when the session enters a hold status, ``resolved_at`` stamped when it leaves
    one — or by ``rehydrate()``, which marks an open hold on an interrupted row
    lost. ``content`` is ``server/sessions/holds.py:snapshot_content``: the card,
    never the resolving identity or a future. Kinds are
    ``orphaned_asks.HOLD_KIND_BY_STATUS``. No FK on ``session_id`` (house pattern,
    as ``session_events``): a hold must never block a session delete."""

    __tablename__ = "session_holds"
    __table_args__ = (Index("ix_session_holds_session_created", "session_id", "created_at"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    session_id: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    content: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)


class SessionView(Base):
    """When one viewer last looked at one session (D-10 read state).

    Unread for that viewer iff this row exists AND ``sessions.last_turn_at`` is later
    than ``viewed_at``. No row = read, so a session nobody has opened (every existing
    and automation-only session) never turns bold. Naive UTC, like ``last_turn_at``;
    written from ``db_utc_now()`` (see ``server/sessions/read_state.py``)."""

    __tablename__ = "session_views"

    identity: Mapped[str] = mapped_column(String, primary_key=True, index=True)
    session_id: Mapped[str] = mapped_column(
        String, ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True)
    viewed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class Automation(Base):
    """Registry state for one code-defined automation. Identity (name, schema,
    behavior) lives in server/automations/; this row stores only mutable state."""

    __tablename__ = "automation"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # stable slug
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    mode: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    config: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    # Optional user-configured cadence (#603): {activeHours?, cron?}. NULL = the
    # code-defined interval/trigger with no gating. Parsed by server/automations/
    # schedule.py; the runner skips a tick outside the active-hours window.
    # none_as_null so clearing via None persists SQL NULL. Nullable so init_db
    # backfills it on the dev SQLite DB without a migration.
    schedule: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True), nullable=True, default=None)
    # Heartbeat the automation bumps while alive; lets the UI flag a stalled loop.
    # timezone=True: _bump_automation_active() (orchestrator.py) writes
    # datetime.now(timezone.utc), an AWARE value — a naive column silently fails
    # on Postgres (asyncpg rejects tz-aware datetimes into a naive column), and
    # that write sits inside a bare `except Exception: log.debug(...)`, so the
    # heartbeat would just stop with no error surfaced.
    last_active_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None)
    # Watermark for cron-scheduled recurring-session dispatch (#603): the most
    # recent cron minute already fired (or a baseline set on first sight). The
    # scheduler only fires strictly-later minutes, so this persists the "already
    # ran" guard across daemon restarts and prevents a double-fire. NULL until the
    # scheduler first evaluates the row. Nullable so init_db backfills it on the
    # dev SQLite DB without a migration.
    last_fired_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class AutomationEvent(Base):
    """One row in an automation's append-only, capped activity feed."""

    __tablename__ = "automation_event"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    automation_id: Mapped[str] = mapped_column(
        String, ForeignKey("automation.id"), nullable=False, index=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, index=True)
    level: Mapped[str] = mapped_column(String, nullable=False, default="info")  # info/warn/error
    # Queryable event code: detected/attempted/recovered/escalated/gave_up/spawned/skipped_duplicate.
    kind: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    summary: Mapped[str] = mapped_column(String, nullable=False)
    target: Mapped[str | None] = mapped_column(String, nullable=True, default=None)  # display-only
    session_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True, default=None)
    detail: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)


class AutomationTargetState(Base):
    """Durable per-target state (retry counters, loop-guard, 'gave up') keyed by
    (automation_id, target). The automation deletes a row when its target reaches
    terminal rest (e.g. PR merged), so the table does not grow unbounded."""

    __tablename__ = "automation_target_state"

    automation_id: Mapped[str] = mapped_column(
        String, ForeignKey("automation.id"), primary_key=True)
    target: Mapped[str] = mapped_column(String, primary_key=True)
    state: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class AutomationOperation(Base):
    """Durable mutation attempt; its opaque token fences all owned-target writes.

    Retained after release/transfer for correlation and provenance. This is live
    exclusion, while AutomationTargetState remains workflow retry/outcome history.
    """

    __tablename__ = "automation_operations"

    token: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    owner: Mapped[str] = mapped_column(String, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)
    targets: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    display_refs: Mapped[dict[str, str]] = mapped_column(JSON, nullable=False, default=dict)
    provenance: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    phase: Mapped[str] = mapped_column(String, nullable=False, default="claimed")
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    # The Session primary key is the launch correlation. No new Session column;
    # no FK here because this reservation must survive before session creation.
    # These three and ``predecessor_token`` are what every ownership lineage walk
    # filters on (``ownership._naming`` per ancestor level, ``_finished`` per transfer
    # hop), so they are indexed (migration 0094, #3230).
    reserved_session_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    session_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    execution_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    stopped_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    execution_sessions: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    predecessor_token: Mapped[str | None] = mapped_column(
        String, ForeignKey("automation_operations.token"), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class AutomationOwnedTarget(Base):
    """Permanent canonical lock row, including while unowned. Never TTL-expired."""

    __tablename__ = "automation_owned_targets"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    operation_token: Mapped[str | None] = mapped_column(
        String, ForeignKey("automation_operations.token"), nullable=True, index=True)


# Dispatch outcome vocabulary (spec 2026-09-12 product automation policy §6).
# ``reverted`` is reserved — nothing writes it in v1. ``superseded`` is the row a
# NEW dispatch closed because it replaced it (a double tap, or a manual dispatch
# over a live claim): its own outcome rather than an ``abandoned`` flavour, so the
# D8 bounce count can exclude it — being replaced is not evidence that the issue
# is unworkable (R3-9). The bounce side derives from this tuple in
# ``server/pm/outcomes.py:FINALISED_BOUNCE_OUTCOMES``; the web mirrors it in
# ``web/src/api/pm.ts:DISPATCH_OUTCOMES``.
DISPATCH_OUTCOMES: tuple[str, ...] = (
    "running", "merged", "no_pr", "pr_gave_up", "needs_human", "reverted", "abandoned",
    "superseded")

# ``cause`` is free text, NOT a vocabulary — the reason behind one of the outcomes
# above. Exactly one cause is READ BACK rather than only displayed, so it is a
# constant here (the one module both the writer in ``server/automations`` and the
# readers in ``server/pm`` can import without a cycle), never a re-typed literal:
DECISION_PROPOSED_CAUSE = "decision_proposed"
# ``no_pr_needed`` (#2660): a ``no_pr`` row whose implement session ended
# ``mark_no_pr("not-needed")`` — the objective was already satisfied. Read back by
# ``_counts_as_attempt`` for the same reason as ``decision_proposed``: it is a finding,
# not a failed attempt, so it must not charge a bounce.
NOT_NEEDED_CAUSE = "no_pr_needed"
# ``left_open_deferred`` (#3107): a ``merged`` row whose close-out left an issue open
# with a ``defer`` disposition (an epic, or awaiting a deploy/condition). Read back by
# ``server/pm/outcomes.py:not_needed_stmt`` — the queue suppresses the issue under the
# same material/backoff rule as a not-needed verdict. Still a merge: it stays an
# attempt (never a bounce) in ``_counts_as_attempt``.
LEFT_OPEN_DEFERRED_CAUSE = "left_open_deferred"
# ``decision_proposed`` sits on a ``no_pr`` row whose session ended with
# ``mark_no_pr("awaiting-decision")`` after proposing a decision (spec 2026-09-18
# §6). Deliberately a cause and not a new outcome: nothing about the dispatch
# differs from any other ending that opened no PR, and a new outcome value would
# have to be taught to every consumer of the tuple above (``server/pm/outcomes.py``,
# ``web/src/api/pm.ts``). It is excluded from the attempt/bounce arithmetic by
# ``server/pm/outcomes.py:_counts_as_attempt`` — a dispatch that stopped to ask the
# owner a question neither failed nor used up a rung of the model ladder.
# The other cause worth knowing about is ``investigation: …`` on a ``no_pr`` row
# with ``dispatch_kind='investigate'`` (spec §5), whose suffix names which of the
# four exits was taken; it is excluded from the same arithmetic by its KIND.

# What a dispatch was for (spec 2026-09-18 §3/§5). ``implement`` opens a PR;
# ``investigate`` (series item 4b) reproduces or correlates and never counts as a
# bounce. NULL on rows written before the column existed reads as ``implement``.
DISPATCH_KINDS: tuple[str, ...] = ("implement", "investigate")


class DispatchOutcome(Base):
    """One row per Backlog Runner dispatch (spec §6, D5): inserted ``running`` at
    spawn, finalised by the runner's sweep. Never overwritten in place — the
    history the queue's ``needs_spec`` skip and the roadmap's bounce chip read.
    Every column but ``id``/``created_at`` is nullable or defaulted so init_db's
    reconcile creates it on both dialects without a hand-written default."""

    __tablename__ = "dispatch_outcomes"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    automation_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    project_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("projects.id"), nullable=True, index=True)
    target_ref: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    body_fingerprint: Mapped[str | None] = mapped_column(String, nullable=True)
    # SET NULL, not a bare FK: the row is written at dispatch time, before a
    # model-approval hold resolves, and approving that hold DELETEs the placeholder
    # sessions row to re-INSERT it under the same id. A bare FK made Postgres refuse
    # that delete (and the archive purge's, #2074). History outlives its session;
    # init_db's _reconcile_fk_on_delete rewrites the live constraint to match.
    session_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True)
    model: Mapped[str | None] = mapped_column(String, nullable=True)
    attempt_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    outcome: Mapped[str | None] = mapped_column(
        String, nullable=True, default="running", index=True)  # DISPATCH_OUTCOMES
    cause: Mapped[str | None] = mapped_column(String, nullable=True)
    pr_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pr_url: Mapped[str | None] = mapped_column(String, nullable=True)
    first_pass_merge: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    dispatch_kind: Mapped[str | None] = mapped_column(String, nullable=True)  # DISPATCH_KINDS
    # #2683: the issue's material identity (``server/pm/outcomes.py:
    # material_fingerprint`` — title, body, labels) when the dispatch SPAWNED, beside
    # ``body_fingerprint``. On a ``no_pr`` / ``NOT_NEEDED_CAUSE`` row the queue
    # suppresses the issue while it still matches. NULL on rows that predate it (a
    # not-needed one falls back to ``body_fingerprint``).
    material_fingerprint: Mapped[str | None] = mapped_column(String, nullable=True)


class BacklogGroup(Base):
    """One planned unit of Backlog Runner work: an ordered group of related
    issue refs the background grouping optimizer decided belong in one PR.

    Rows are written generation-at-a-time by the grouper (a refresh REPLACES
    the previous generation wholesale) and consumed read-only by the runner's
    selection path and the automations API. ``refs`` is ordered, primary
    first; ``rank`` is the group's priority within its generation (0 = next).
    ``consumed_at`` is stamped when the runner claims the group, purely for
    the UI — correctness never depends on it (claimed issues drop out of the
    live candidate pool, so a consumed group can't be re-selected).

    Every non-key column is NULLABLE (the SQLite reconcile rule — see
    MergedPr's docstring); timestamps are ISO-8601 TEXT for direct JSON use.
    """

    __tablename__ = "backlog_groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    generation: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    rank: Mapped[int | None] = mapped_column(Integer, nullable=True)
    repo: Mapped[str | None] = mapped_column(String, nullable=True)
    refs: Mapped[list | None] = mapped_column(JSON, nullable=True)
    titles: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    rationale: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[str | None] = mapped_column(String, nullable=True)
    consumed_at: Mapped[str | None] = mapped_column(String, nullable=True)
    # Generation-level, stamped on every row of the generation: True when the
    # grouping model's reply was unparseable and the plan is the parser's
    # all-singletons fallback (#2217). NULL on pre-flag generations = False.
    degraded: Mapped[bool | None] = mapped_column(Boolean, nullable=True)


class CapacityPlanRow(Base):
    """The capacity governor's current plan (spec 2026-09-19 §4, D5): ONE row,
    ``id = "current"``, rewritten every tick. Never the human's policy — the runner
    merges this over policy at read time (phase 2). Every non-key column nullable
    so reconcile creates it on both dialects."""

    __tablename__ = "capacity_plans"

    id: Mapped[str] = mapped_column(String, primary_key=True, default="current")
    computed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    push_level: Mapped[str | None] = mapped_column(String, nullable=True)
    applied: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    fleet_concurrency: Mapped[int | None] = mapped_column(Integer, nullable=True)
    per_product: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    pending: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    budget: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    binding: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    reasons: Mapped[list | None] = mapped_column(JSON, nullable=True)
    defects: Mapped[list | None] = mapped_column(JSON, nullable=True)


class CiRun(Base):
    """One completed GitHub Actions workflow run (CI/CD Doctor sensing).
    id is the GitHub run id (globally unique). All non-PK columns nullable so
    init_db backfills the dev SQLite DB without a migration."""

    __tablename__ = "ci_run"

    # GitHub run/job ids are int64 (e.g. 32407697884) — Integer (32-bit) only
    # "worked" here because SQLite is dynamically typed; Postgres rejects
    # any value above 2^31-1 with "integer out of range".
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    repo: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    workflow_path: Mapped[str | None] = mapped_column(String, nullable=True)
    event: Mapped[str | None] = mapped_column(String, nullable=True)
    head_sha: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    head_branch: Mapped[str | None] = mapped_column(String, nullable=True)
    conclusion: Mapped[str | None] = mapped_column(String, nullable=True)
    created_ts: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    duration_s: Mapped[float | None] = mapped_column(Float, nullable=True)


class CiJob(Base):
    """One job (== status-check context) inside a CiRun. sha/branch/created_ts
    are denormalized from the run so the analyzers query a single table."""

    __tablename__ = "ci_job"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)  # GitHub job id
    run_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    repo: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    name: Mapped[str | None] = mapped_column(String, nullable=True)
    conclusion: Mapped[str | None] = mapped_column(String, nullable=True)
    duration_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    head_sha: Mapped[str | None] = mapped_column(String, nullable=True)
    head_branch: Mapped[str | None] = mapped_column(String, nullable=True)
    created_ts: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)


class CiTestResult(Base):
    """One test-case outcome parsed from a run's JUnit artifact."""

    __tablename__ = "ci_test_result"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    repo: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    run_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    suite: Mapped[str | None] = mapped_column(String, nullable=True)
    test_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    outcome: Mapped[str | None] = mapped_column(String, nullable=True)  # passed/failed/error/skipped
    time_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Parsed failure/error message (truncated) — surfaced in flaky-test findings.
    message: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    head_sha: Mapped[str | None] = mapped_column(String, nullable=True)
    head_branch: Mapped[str | None] = mapped_column(String, nullable=True)
    created_ts: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)

    # Backstop for the ingest-side dedupe above. NULLs compare as distinct in SQL, so
    # rows with a NULL suite/test_id are NOT covered — ingest-side dedupe is the
    # primary guard, this catches concurrent-tick races. Created on the live DB by
    # scripts/viberpit-db-compact.py (create_all does not add constraints to an
    # existing table).
    #
    # Migration-order warning: when the Postgres migration (sub-project 1b) adds
    # this same unique constraint, it MUST run AFTER scripts/viberpit-db-compact.py
    # has deduped the table. Creating uq_ci_test_result_run_suite_test on the
    # un-compacted table fails outright — ~430k existing duplicate rows violate it.
    #
    # (repo, created_ts) composite: every doctor tick scans "this repo, this
    # window" (cicd_doctor.flake_counts_stmt). The separate single-column indexes
    # above cannot serve that pair, so Postgres chose a Parallel Seq Scan over the
    # whole 26.4M-row table — 65s per tick per repo on 2026-08-29. Like the unique
    # constraint above, create_all does NOT add indexes to an existing table and
    # deploys do not run `alembic upgrade`, so on a live DB this must be created by
    # hand (CREATE INDEX CONCURRENTLY — it takes minutes and must not hold a lock).
    __table_args__ = (
        UniqueConstraint("run_id", "suite", "test_id",
                         name="uq_ci_test_result_run_suite_test"),
        Index("ix_ci_test_result_repo_created_ts", "repo", "created_ts"),
    )


class CiTestDaily(Base):
    """Per-(repo, test, day) outcome counts, rolled up from CiTestResult.

    Flaky-test detection needs the RATE at which a test fails, not each individual
    passing row. Raw passed/skipped rows older than raw_retention_days are folded in
    here and then dropped (CicdDoctorLoop._rollup_passed); failed rows stay raw for
    retention_days because findings quote their message.

    Every non-key column is NULLABLE — the SQLite reconcile rule (see
    test_schema_reconcile_coverage): init_db can only backfill nullable columns.
    """

    __tablename__ = "ci_test_daily"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    repo: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    test_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    # 'YYYY-MM-DD' UTC. A string, not a Date. Bucketed in SQL by the fold
    # (cicd_doctor.rollup_day_expr, per-dialect) — pinned to the Python reference
    # datetime.fromtimestamp(ts, utc).strftime('%Y-%m-%d') by an oracle test, so
    # the value is identical on SQLite and Postgres (#833).
    day: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    passed: Mapped[int | None] = mapped_column(Integer, nullable=True, default=0)
    # Reserved: no writer currently populates this. Failed rows are kept raw
    # (never folded into CiTestDaily) for the full retention window because
    # findings quote their message — see the class docstring.
    failed: Mapped[int | None] = mapped_column(Integer, nullable=True, default=0)
    skipped: Mapped[int | None] = mapped_column(Integer, nullable=True, default=0)

    __table_args__ = (
        UniqueConstraint("repo", "test_id", "day", name="uq_ci_test_daily"),
    )


class CiFinding(Base):
    """A persistent CI/CD Doctor finding: fingerprint-deduped, lifecycle
    open -> resolved. issue_number links the filed ci-doctor GitHub issue."""

    __tablename__ = "ci_finding"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    repo: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    kind: Mapped[str | None] = mapped_column(String, nullable=True)
    fingerprint: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    status: Mapped[str | None] = mapped_column(String, nullable=True, default="open")
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    detail: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    issue_number: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    # True once the linked issue is confirmed closed. NULL/False means it is still
    # open on GitHub — either an active finding, or a resolve whose close failed and
    # must be retried. Kept alongside issue_number so a recurrence can reopen it.
    issue_closed: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    first_seen_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=_utcnow)
    # timezone=True to match last_seen_at directly above: both are written with
    # _utcnow() (AWARE) from cicd_doctor.py and resolved_at is also compared
    # against an aware cutoff (`resolved_at < finding_cutoff`) during retention
    # pruning. A naive column here silently breaks both the write and the
    # comparison on Postgres — keep the two columns consistent.
    last_seen_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=_utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None)


class ArchiveReviewFinding(Base):
    """A durable Archive Audit finding (Phase 4, #1611): in ``propose`` mode a
    session re-classified ``premature`` gets ONE open finding instead of an
    automatic reopen — a human decides via the action provider (retain the
    archived state, or reopen for another turn). Deduped by ``session_id``:
    once a finding is decided (``retained``/``reopened``) a later tick must
    never resurrect it, even if the session is (still, again) premature —
    that would silently undo the human's decision. An ``open`` finding whose
    session no longer classifies premature self-resolves.

    Every column is nullable so `_reconcile_columns` adds the table on both
    dialects without a hand migration; every timestamp is naive UTC
    (server/db/clock.py)."""

    __tablename__ = "archive_review_finding"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    session_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    repo: Mapped[str | None] = mapped_column(String, nullable=True)
    goal: Mapped[str | None] = mapped_column(Text, nullable=True)
    bucket: Mapped[str | None] = mapped_column(String, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # open -> retained | reopened | resolved. retained/reopened are a durable human
    # decision; resolved means the underlying premature condition cleared on its own.
    status: Mapped[str | None] = mapped_column(String, nullable=True, default="open")
    decided_by: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Set when an auto_reopen attempt actually failed (e.g. ArchiveMissingError on a
    # legacy row whose archive directory is gone). Gates persist_findings from
    # re-attempting the SAME session automatically every tick (issue #1906) while the
    # finding stays "open" for a human to retain/reopen manually via the action provider.
    auto_reopen_failed: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    # Set on a "reopened" finding whose session lives on a worker the primary daemon
    # cannot dial (#3142): only the edge holds the mTLS client identity workers accept,
    # so the edge's pass (archive_audit.run_edge_unarchive_pass) does the unarchive and
    # clears it.
    awaiting_edge_unarchive: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True, default=None)
    first_seen_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    last_seen_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)

    __table_args__ = (
        UniqueConstraint("session_id", name="uq_archive_review_finding_session"),
    )


class SessionFeedback(Base):
    """A report a coding session made about ViberPit itself via the `report_feedback`
    session tool (session tools spec §4–§5). Fingerprint-deduped; Phase 2's filer turns
    `pending` rows into `session-feedback` GitHub issues and links `issue_number`.

    Every column is nullable so `_reconcile_columns` adds the table's columns on both
    dialects without a hand migration; `reported_at` is naive UTC like every other
    timestamp column (DB clock rule, server/db/clock.py)."""

    __tablename__ = "session_feedback"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    session_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    fingerprint: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    category: Mapped[str | None] = mapped_column(String, nullable=True)
    impact: Mapped[str | None] = mapped_column(String, nullable=True)
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    evidence: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Snapshot of the reporting session: repo, branch, origin, origin_ref, engine,
    # model, host, account (display name only), session_url.
    context: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    # pending | filed | merged | capped | throttled | dismissed (server/sessions/feedback.py)
    # | archived (aged out of the inbox, server/automations/session_feedback.py)
    status: Mapped[str | None] = mapped_column(String, nullable=True, default="pending")
    issue_number: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    reported_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    filed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    # How an operator inbox action settled the row (#2936), e.g.
    # {"kind": "filed_cluster", "issue": 2909} | {"kind": "attached_issue", "issue": N}
    # | {"kind": "attached_session", "sessionId": ...} | {"kind": "dismissed_fixed", "pr": N}
    # | {"kind": "aged_out", "at": iso} (status archived) | {"kind": "restored", "at": iso}
    # (back to pending; never aged out again). NULL for rows the filer settled on its own.
    resolution: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)

    __table_args__ = (
        UniqueConstraint("session_id", "fingerprint", name="uq_session_feedback_session_fp"),
    )


class ErrorSignature(Base):
    """One kind of WARNING+ log record, deduplicated by fingerprint (error-triage
    spec §5). The sink (server/obs/errsink.py) upserts counts and a recent sample;
    the error-triage automation files issues and drives the status lattice
    observed → filed → resolved, muted from any state.

    Every column is nullable so `_reconcile_columns` adds the table on both
    dialects; every timestamp is naive UTC (server/db/clock.py)."""

    __tablename__ = "error_signatures"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    fingerprint: Mapped[str | None] = mapped_column(String, nullable=True, unique=True, index=True)
    source: Mapped[str | None] = mapped_column(String, nullable=True)      # edge | daemon | client
    level: Mapped[str | None] = mapped_column(String, nullable=True)       # WARNING | ERROR | CRITICAL
    logger: Mapped[str | None] = mapped_column(String, nullable=True)
    event: Mapped[str | None] = mapped_column(String, nullable=True)
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    sample_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    sample_exc: Mapped[str | None] = mapped_column(Text, nullable=True)
    # request_id, proc_epoch, host, app_version, url of the sample + recent_sessions (≤5 ids)
    sample_context: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    sample_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    count: Mapped[int | None] = mapped_column(Integer, nullable=True, default=0)
    # Occurrences since the last file or comment; the sink adds, the triage tick subtracts.
    count_since_filed: Mapped[int | None] = mapped_column(Integer, nullable=True, default=0)
    # observed | filed | resolved | muted
    status: Mapped[str | None] = mapped_column(String, nullable=True, default="observed", index=True)
    issue_number: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    # The repo ``issue_number`` was filed into (error-triage's ``target_repo`` at
    # file time), NOT the fingerprint's origin. Issue numbers are only unique
    # within a repo, so without this a `target_repo` repoint leaves an old row and
    # a new one able to collide on the same number and be merged into one family
    # (server/pm/error_family.py) — nullable so pre-existing rows read as before
    # (#1963).
    repo: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    muted_by: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    first_seen_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    last_seen_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    filed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    last_commented_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    issue_closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    muted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)


# ---------------------------------------------------------------------------
# Phase-3 plotroom tables: merged PR timeline, group runs/failures, deploy cfg
# ---------------------------------------------------------------------------


class MergedPr(Base):
    """One row per merged PR, carrying waypoint timestamps for the pipeline
    deploy-chain and lead-time metrics (SPEC §2 — PRTIMELINE CAPTURE).

    Timestamps are ISO-8601 TEXT strings (not epoch ints) because they feed
    directly into the JSON SSE payload without conversion — unlike the epoch-int
    approach in MergeQueueObservation which models internal polling state.

    Every non-key column is NULLABLE (the SQLite reconcile rule — see
    test_schema_reconcile_coverage). merged_at is the insertion trigger and is
    ALWAYS written by the timeline store (writer-side invariant), but stays
    nullable at the schema level so reconcile can add it to an existing DB.
    Composite PK (repo, number). Upsert uses COALESCE(excluded.X, X)
    first-value-wins semantics (caller's job).
    """

    __tablename__ = "merged_prs"

    repo: Mapped[str] = mapped_column(String, primary_key=True)
    number: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    url: Mapped[str | None] = mapped_column(String, nullable=True)
    # Writer-side invariant: always set on insert (the merge observation).
    merged_at: Mapped[str | None] = mapped_column(String, nullable=True)
    merge_commit_sha: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[str | None] = mapped_column(String, nullable=True)
    first_green_at: Mapped[str | None] = mapped_column(String, nullable=True)
    enqueued_at: Mapped[str | None] = mapped_column(String, nullable=True)
    qa_live_at: Mapped[str | None] = mapped_column(String, nullable=True)
    prod_live_at: Mapped[str | None] = mapped_column(String, nullable=True)


class GroupRun(Base):
    """One completed merge-group CI run whose checks all concluded SUCCESS|SKIPPED|NEUTRAL.

    Supplies duration samples for the MERGEETASIM p50/p90 ETA analytic (SPEC §1).
    completed_at is unique per repo — one canonical record per run completion.
    """

    __tablename__ = "group_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    repo: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    duration_secs: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # ISO-8601 TEXT — see MergedPr docstring for rationale vs. epoch int.
    completed_at: Mapped[str | None] = mapped_column(String, nullable=True)

    __table_args__ = (
        UniqueConstraint("repo", "completed_at", name="uq_group_runs_repo_completed_at"),
    )


class GroupFailure(Base):
    """One failed/timed-out check within a merge-group run (SPEC §1 — eject probability).

    Deduped on (repo, group_sha, check_name): INSERT OR IGNORE semantics (caller's job).
    conclusion: FAILURE | TIMED_OUT | STARTUP_FAILURE.
    """

    __tablename__ = "group_failures"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    repo: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    check_name: Mapped[str | None] = mapped_column(String, nullable=True)
    group_sha: Mapped[str | None] = mapped_column(String, nullable=True)
    # ISO-8601 TEXT — see MergedPr docstring for rationale vs. epoch int.
    observed_at: Mapped[str | None] = mapped_column(String, nullable=True)
    conclusion: Mapped[str | None] = mapped_column(String, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "repo", "group_sha", "check_name",
            name="uq_group_failures_repo_sha_check",
        ),
    )


class RepoDeployConfig(Base):
    """Per-repo deploy-environment configuration (SPEC §3).

    environments: JSON text — list of {name, healthUrl, auto, shaKey?}.
    enabled gates whether deploy health polling runs for this repo.
    """

    __tablename__ = "repo_deploy_config"

    repo: Mapped[str] = mapped_column(String, primary_key=True)
    environments: Mapped[str | None] = mapped_column(String, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


# ---------------------------------------------------------------------------
# Power-user feature tables: SessionPreset, PromptTemplate, PermissionProfile
# ---------------------------------------------------------------------------


class SessionPreset(Base):
    """A named bundle of session launch settings (account, model, repo, etc.)
    that can be selected in the DispatchBar to pre-fill all fields at once."""

    __tablename__ = "session_presets"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    name: Mapped[str] = mapped_column(String, nullable=False)
    repo: Mapped[str | None] = mapped_column(String, nullable=True)
    account: Mapped[str | None] = mapped_column(String, nullable=True)
    model: Mapped[str | None] = mapped_column(String, nullable=True)
    permission_mode: Mapped[str | None] = mapped_column(String, nullable=True)
    initial_prompt: Mapped[str | None] = mapped_column(String, nullable=True)
    branch_strategy: Mapped[str | None] = mapped_column(String, nullable=True)
    permission_profile_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)

    __table_args__ = (
        UniqueConstraint("name", name="uq_session_presets_name"),
    )


class PromptTemplate(Base):
    """A named, server-stored prompt template with {{variable}} placeholders,
    insertable from the DispatchBar or in-session composer."""

    __tablename__ = "prompt_templates"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    name: Mapped[str] = mapped_column(String, nullable=False)
    content: Mapped[str | None] = mapped_column(String, nullable=True)
    variables: Mapped[list | None] = mapped_column(JSON, nullable=True, default=None)
    tags: Mapped[list | None] = mapped_column(JSON, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)

    __table_args__ = (
        UniqueConstraint("name", name="uq_prompt_templates_name"),
    )


class PermissionProfile(Base):
    """A named, ordered list of tool patterns (e.g. 'Bash(git *)', 'Read')
    applied at session spawn to set the allowlist in one click."""

    __tablename__ = "permission_profiles"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    name: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str | None] = mapped_column(String, nullable=True)
    mode: Mapped[str | None] = mapped_column(String, nullable=True)
    patterns: Mapped[list | None] = mapped_column(JSON, nullable=True, default=None)
    # Set only on the auto-managed always-allow profiles (spec 2026-10-11 §2): NULL for every
    # user-authored profile. Scoped profiles are hidden from, and read-only in, the profiles API.
    scope: Mapped[str | None] = mapped_column(String, nullable=True)
    scope_key: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)

    __table_args__ = (
        UniqueConstraint("name", name="uq_permission_profiles_name"),
    )


class PermissionRuleStats(Base):
    """Metadata for one standing always-allow rule (spec 2026-10-11 §2). The RULE itself is
    the pattern string in its scoped PermissionProfile.patterns — this row only records who
    made it, when, and how often it fired. Its id is the rule's public id."""

    __tablename__ = "permission_rule_stats"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    profile_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    pattern: Mapped[str] = mapped_column(String, nullable=False)
    created_by: Mapped[str] = mapped_column(String, nullable=False)
    created_via: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.utcnow)
    hit_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    last_hit_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (UniqueConstraint("profile_id", "pattern", name="uq_permission_rule_stats_profile_pattern"),)


class Host(Base):
    """A session-executing host in the fleet.

    One row per daemon the edge may dispatch to. ``endpoint`` uses the same grammar
    ``server.ipc.paths.parse_endpoint`` accepts (``unix:///path`` or
    ``https://host:port``), so a single-host deployment is just a one-row fleet.

    The probe-written columns are all nullable: a host that has never been probed
    reports UNKNOWN, not false. Ranking treats unknown health as NOT dispatchable —
    assuming an unprobed host is up is how you dispatch into one that has been down
    since boot.
    """

    __tablename__ = "hosts"

    name: Mapped[str] = mapped_column(String, primary_key=True)
    endpoint: Mapped[str] = mapped_column(String, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Operator-set relative preference; multiplies the computed score.
    weight: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    # Hard cap on concurrent sessions; NULL = uncapped.
    max_sessions: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    # --- operator-set upgrade config (NULL = in-app upgrade not configured) ---
    # ssh destination ([user@]host, validated against server.deploy.steps.SSH_HOST_RE)
    # and the absolute checkout path on that host (SSH_REPO_RE). Both feed argv of a
    # sudo-capable ssh command, so the API validates them with the SAME patterns the
    # deploy controller uses for VIBERPIT_DAEMON_SSH_HOST/_REPO.
    ssh_host: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    repo_path: Mapped[str | None] = mapped_column(String, nullable=True, default=None)

    # --- probe-written state (nullable = "not yet known") ---
    healthy: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    last_probe_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    last_error: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    sha: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    protocol: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    load_avg: Mapped[float | None] = mapped_column(Float, nullable=True, default=None)
    # `/info.cpuCount`: the ranker scores load_avg per core. NULL = runner predates it.
    cpu_count: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    mem_available_mb: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    active_sessions: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    # Fresh `git rev-parse --short HEAD` of the daemon's checkout (reported as
    # /info.checkoutSha). Differs from `sha` (the PROCESS's start-time HEAD) after an
    # edge-only deploy updated the checkout without a restart. Nullable: reconcile adds it.
    checkout_sha: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Last-seen `/info.engines` — per-engine availability as this runner advertised it
    # (see server/sessions/host_engines.py for the shape and the one parser). NULL is
    # "never probed, or probed a daemon that predates the advertisement", which the
    # parser resolves to the legacy Claude-only default for one upgrade window. Stored
    # rather than re-probed at dispatch time so ranking can FILTER candidates without an
    # RPC per host; the chosen host is still re-checked live before a non-Claude launch.
    engines: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True), nullable=True, default=None)
    # Last-seen `/info.platforms` (see server/sessions/host_platforms.py). NULL = never
    # probed, or a daemon predating the advertisement; the one parser reads it as Linux only.
    platforms: Mapped[list | None] = mapped_column(
        JSON(none_as_null=True), nullable=True, default=None)
    # Per-host display target (server/sessions/display_target.py): ``host:<name>`` sends this
    # host's GUI sessions to that fleet host's desktop; NULL = local. ``display_ssh_host`` is
    # the ssh destination ON THIS (source) host, logging in as the user its sessions run as,
    # that the TARGET's bridge ssh's into (falls back to ``ssh_host``; the edge broker sends
    # it as ``sshDests``); ``display_bridge`` is the probe's snapshot of this host's bridge
    # ({accepts, active}).
    display_target: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    display_ssh_host: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    display_bridge: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True), nullable=True, default=None)


class DeployStateRow(Base):
    """Single-row (id='singleton') record of the fleet's deployed version (spec §1).

    Written by the deploy controller once the edge is healthy on a target; read by the
    fleet probe's version-skew gate and by ``server.deploy.runner_sync`` at runner boot.
    Every column but the PK is nullable so init_db reconciles it without a migration.
    """

    __tablename__ = "deploy_state"

    id: Mapped[str] = mapped_column(String, primary_key=True, default="singleton")
    deployed_sha: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    deployed_short: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Full sha of the last deploy whose diff was daemon-changing: a runner PROCESS older
    # than this is stale even if its checkout is current.
    daemon_sha: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    deployed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    deployed_by: Mapped[str | None] = mapped_column(String, nullable=True, default=None)


class DaemonLease(Base):
    """Fleet-wide single-holder leases; today only ``name='primary'`` (#852).

    ``VIBERPIT_DAEMON_ROLE`` is per-host env config — nothing structural stops two
    hosts both being configured ``primary``, and two primaries double-drive every
    fleet-global automation with no detection (the 2026-08-30 incident shape). This
    row turns that runbook invariant into a checked one: a primary daemon must hold
    the lease to finish ``start()``, renews it on a heartbeat, and a second primary
    fails its boot loudly instead of silently double-driving.

    ``fence`` increments on every (re-)acquisition; renew/release are conditional on
    it, so a daemon whose lease was taken over (fenced) cannot resurrect it by
    heartbeating with the stale fence. Holder identity is the HOST name — same-host
    re-acquisition is always allowed (systemd guarantees one daemon per host), so a
    crash restart of the real primary never waits out the TTL.
    """

    __tablename__ = "daemon_leases"

    name: Mapped[str] = mapped_column(String, primary_key=True)
    # Writer-side invariants: always set by acquire; defaults exist only so the
    # SQLite reconcile path could synthesize them (see test_schema_reconcile_coverage).
    holder: Mapped[str] = mapped_column(String, nullable=False, default="")
    fence: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    acquired_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=datetime.utcnow)
    renewed_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=datetime.utcnow)


class HostHeartbeat(Base):
    """Fenced per-host daemon heartbeat (spec 002 FR-101).

    Written only by the named host (fenced renew in host_heartbeat.beat) or by the
    primary bumping the fence to declare the host dead (host_heartbeat.declare_dead).
    Liveness is DERIVED from beat_at — never stored (FR-102)."""

    __tablename__ = "host_heartbeats"

    host: Mapped[str] = mapped_column(String, primary_key=True)
    beat_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.utcnow)
    fence: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    epoch: Mapped[str | None] = mapped_column(String, nullable=True)


class McpServerHealth(Base):
    """Latest observed MCP connection status per (account, host, server) — spec 2026-10-09.

    Written by session drivers (source='session') and the on-demand probe (source='probe').
    The single source of needs-auth for Settings › MCP and the OAuth account picker."""

    __tablename__ = "mcp_server_status"
    __table_args__ = (UniqueConstraint("account", "host", "server", name="uq_mcp_server_status_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account: Mapped[str] = mapped_column(String, nullable=False)
    host: Mapped[str] = mapped_column(String, nullable=False)
    server: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    tool_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    scope: Mapped[str | None] = mapped_column(String, nullable=True)
    session_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # The last tool list a ``connected`` observation carried (D-16b), as
    # ``McpTool.to_wire`` dicts, and when it was seen. Kept across observations without a
    # list (disabled, failed, a ``toolCount``-only reply): Settings has no live session.
    tools: Mapped[list | None] = mapped_column(JSON(none_as_null=True), nullable=True,
                                               default=None)
    tools_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class McpGrantHealth(Base):
    """Durable refresh health per shared-store grant key (MCP overhaul phase 3).

    Written by the edge's refresh tick (``server/mcp_health/grant_health.py``). ``alerted_for``
    is ``f"{state}:{generation}"`` (generation = ``last_ok_at`` ISO+Z, or ``never``) so a
    dead or expired grant pushes at most once per generation. Every non-PK column is nullable
    so reconcile can add any of them on both dialects."""

    __tablename__ = "mcp_grant_health"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    server: Mapped[str | None] = mapped_column(String, nullable=True)
    state: Mapped[str | None] = mapped_column(String, nullable=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_outcome: Mapped[str | None] = mapped_column(String, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String, nullable=True)
    consecutive_failures: Mapped[int | None] = mapped_column(Integer, nullable=True)
    alerted_for: Mapped[str | None] = mapped_column(String, nullable=True)
    alerted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class McpServerScope(Base):
    """Global default for one MCP server key (spec 2026-10-09): enabled or not for new sessions."""

    __tablename__ = "mcp_server_scope"

    server: Mapped[str] = mapped_column(String, primary_key=True)
    default_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # Settings default per tool (D-16b): ``{tool: enabled}``; an absent tool is enabled.
    # A row written only for a tool default carries ``default_enabled=True``, which
    # ``resolve.effective_disabled`` reads exactly as no row.
    tool_defaults: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)


class McpRepoRule(Base):
    """Per-repo override of an MCP server's default. ``repo`` is stored lower-cased (GitHub slugs
    are case-insensitive)."""

    __tablename__ = "mcp_repo_rule"
    __table_args__ = (UniqueConstraint("repo", "server", name="uq_mcp_repo_rule_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    repo: Mapped[str] = mapped_column(String, nullable=False)
    server: Mapped[str] = mapped_column(String, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


# ---------------------------------------------------------------------------
# AI-native SDLC artifact-chain spine (#795 Phase 1 / #796)
#
# An Initiative is one unit of work as it moves through the lifecycle
# intake → design → plan → build → deploy → maintain → done, carrying an
# ordered chain of InitiativeArtifacts (its intent, spec, and plan documents).
#
# Deliberately NOT modelled here: per-initiative state-machine counters
# (retry/loop-guard/"gave up"). Those reuse the existing AutomationTargetState
# table keyed by the initiative slug — there is no separate counter table, so
# the one durable state store the automations already share is the single
# source of truth (constitution VI).
#
# Every non-key column is nullable so init_db()'s _reconcile_columns can
# ALTER-ADD it to an existing DB on any dialect (the deploy path runs reconcile,
# never `alembic upgrade`). slug/repo/title/stage/status/kind/repo_path are
# writer-side invariants (always set on insert) even though the schema permits
# NULL — the same pattern as MergedPr / BacklogGroup.
# ---------------------------------------------------------------------------


# Ordered lifecycle stages an Initiative moves through. Single source of truth:
# import this instead of re-inlining the sequence (constitution VI).
INITIATIVE_STAGES: tuple[str, ...] = (
    "intake", "design", "plan", "build", "deploy", "maintain", "done")

# Coarse status an Initiative can rest in, orthogonal to its stage.
INITIATIVE_STATUSES: tuple[str, ...] = (
    "proposed", "active", "awaiting_human", "blocked", "done")

# The three artifact kinds that make up an initiative's document chain, in order.
INITIATIVE_ARTIFACT_KINDS: tuple[str, ...] = ("intent", "spec", "plan")


class Initiative(Base):
    """One unit of work tracked across the AI-native SDLC lifecycle.

    ``slug`` is the stable, human-readable identity (unique) and the key under
    which per-initiative state-machine counters live in AutomationTargetState.
    ``stage`` advances through INITIATIVE_STAGES; ``status`` is the orthogonal
    rest-state in INITIATIVE_STATUSES. ``origin`` records what spawned the
    initiative (e.g. "backlog-runner") and ``origin_ref`` an optional pointer
    back to it (e.g. an issue ref).
    """

    __tablename__ = "initiatives"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    # Writer-side invariant: always set. Nullable + unique so reconcile can
    # ALTER-ADD it; a unique index over a nullable column allows many NULLs on
    # both SQLite and Postgres, which never occur in practice (slug is required).
    slug: Mapped[str | None] = mapped_column(String, nullable=True, unique=True, index=True)
    repo: Mapped[str | None] = mapped_column(String, nullable=True)
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    # Lifecycle position; default is the first INITIATIVE_STAGES entry.
    stage: Mapped[str | None] = mapped_column(String, nullable=True, default="intake")
    # Rest-state; default is the first INITIATIVE_STATUSES entry.
    status: Mapped[str | None] = mapped_column(String, nullable=True, default="proposed")
    origin: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    origin_ref: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # --- spec 003 overlay (epic pointer for GitHub Projects v2 mirror) ---
    epic_repo: Mapped[str | None] = mapped_column(String, nullable=True)
    epic_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # --- PM product layer (phase 1 groundwork; design 2026-08-31) ---
    # Owning project; nullable so pre-PM initiatives keep working unlinked.
    project_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("projects.id"), nullable=True, index=True)
    # Program → phase nesting, mirrored from GitHub's sub-issue parent when the
    # parent is itself an adopted epic (roadmap 5S plan, Standardize 3). NULL =
    # a root initiative. Programs are derived nodes: their stage and tier come
    # from their phases and they are never advanced or back-synced directly.
    parent_initiative_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("initiatives.id"), nullable=True, index=True)
    # What the synthesizer last did with one of this row's gates under the
    # product's risk tolerance (spec 2026-09-14 §8): the payload built by
    # `server/sdlc/gates.py:auto_gate_record` — {gate, at, tolerance, outcome,
    # detail} — overwritten by each resolution. NULL = never auto-resolved.
    # Nullable so reconcile ALTER-ADDs it on both dialects (0046 records it).
    last_auto_gate: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    # How many MaterializationProposal rows existed when a human last tapped
    # "Decompose again" (#1582). The synthesizer's exhaustion budget is counted
    # from HERE, not from zero, so a deliberate retry buys real attempts back.
    #
    # A baseline rather than a delete: the attempt ORDINAL (the same total count)
    # is the decompose session's dedupe key, so removing the rows to lower the
    # count — the only way out before this column — would mint a key that has
    # already been used and hand the loop the previous attempt's finished session
    # (C4-R15). NULL = never retried, which is the same budget as 0.
    materialize_retry_baseline: Mapped[int | None] = mapped_column(
        Integer, nullable=True, default=None)
    # timezone=True to match the newer tables: both default to _utcnow() (AWARE),
    # which asyncpg rejects into a naive `timestamp without time zone` column.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class InitiativeArtifact(Base):
    """One document in an Initiative's artifact chain (intent → spec → plan).

    ``repo_path`` is where the artifact lives in the repo; ``commit_sha`` /
    ``pr_number`` / ``pr_url`` are stamped once it is committed and proposed;
    ``session_id`` / ``model`` record which ViberPit session (and which model)
    authored it. All are nullable — an intent may exist before any commit.
    """

    __tablename__ = "initiative_artifacts"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    initiative_id: Mapped[str] = mapped_column(
        String, ForeignKey("initiatives.id"), nullable=True, index=True)
    # intent | spec | plan (INITIATIVE_ARTIFACT_KINDS).
    kind: Mapped[str | None] = mapped_column(String, nullable=True)
    repo_path: Mapped[str | None] = mapped_column(String, nullable=True)
    commit_sha: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    pr_number: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    pr_url: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    session_id: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    model: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    #: Set only when the prompt was NOT seeded from the normal committed
    #: upstream file — e.g. ``"owner/repo#42"`` for an epic-adoption initiative's
    #: spec stage, which has no ``intent.md`` to read (#2159). None otherwise.
    upstream_ref: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    #: When the synthesizer armed GitHub auto-merge on ``pr_number`` (spec
    #: 2026-09-14 §6). Nullable so ``_reconcile_columns`` adds it on both
    #: dialects; its ONLY job is idempotence — a set value means the loop has
    #: already spent its one ``gh`` call on this PR and must never re-run it.
    #: A refusal deliberately leaves it None so the next tick retries.
    auto_merge_armed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None)
    # --- artifact frontmatter contract (issue #2161) ---
    # Whether pm-sync's last successful read of `repo_path` found a `---`
    # frontmatter fence at all. None = never checked (no committed doc read
    # yet, or every read so far has failed); False is the only value
    # `roadmap_health` treats as "flag it" — a genuine absence, not an
    # unchecked row (server/pm/artifactdoc.py module docstring).
    frontmatter_present: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    # The frontmatter's `epic:` value verbatim ("owner/repo#N"), or None if
    # unstated. Backs `roadmap_health`'s "epic closed but initiative not done"
    # check; never written back to `epic_repo`/`epic_number` here — that
    # happens on the owning Initiative (see apply_artifact_frontmatter).
    frontmatter_epic: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # The frontmatter's `capabilities:` list verbatim, or None if unstated.
    frontmatter_capabilities: Mapped[list | None] = mapped_column(JSON, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)


# ---------------------------------------------------------------------------
# SDLC Maintain loop — the triage queue (#795 Phase 2 / #804)
#
# One row per control-band incident: a deterministic breach detected by
# server/sdlc/control_bands.py, filed by the control-band-monitor automation, and
# dispositioned either by ViberPit (a 3σ breach queues itself for SDLC Intake) or
# by a human (triage now / schedule / dismiss-with-reason).
#
# Why a table and not AutomationTargetState: that store holds per-target
# state-machine COUNTERS (attempts, backoff, gave-up flags) — see the Initiative
# block above, which deliberately uses it for exactly that. A triage item is
# durable domain data with a human disposition, an ordering, an audit trail and
# an API of its own, so it earns a row. The monitor's own retry/cap counters DO
# still live in AutomationTargetState, unchanged.
#
# Same nullability rule as the Initiative block: every non-key column is nullable
# so _reconcile_columns can ALTER-ADD it on any dialect. key/metric/status are
# writer-side invariants (always set on insert).
# ---------------------------------------------------------------------------

# Lifecycle of a triage item. Single source of truth — import this rather than
# re-inlining the strings (the API validator and the web client both read it).
#
#   open       — filed, awaiting a disposition (every 1σ item rests here)
#   diagnosing — a read-only 2σ diagnosis session is attached (session_id)
#   scheduled  — a human deferred it until scheduled_for
#   queued     — queued for SDLC Intake; the intake seam picks these up
#   intake     — Intake has spawned the intent session (initiative_slug set)
#   dismissed  — a human closed it with a reason
TRIAGE_STATUSES: tuple[str, ...] = (
    "open", "diagnosing", "scheduled", "queued", "intake", "dismissed")

# Statuses a re-detected breach may NOT overwrite: once a human (or Intake) has
# acted on an incident, a later tick observing the same ongoing breach must not
# silently reopen it. The monitor refreshes the measurements on these rows but
# leaves the disposition alone.
TRIAGE_TERMINAL_STATUSES: frozenset[str] = frozenset({"dismissed", "intake"})


class TriageItem(Base):
    """One control-band incident in the SDLC triage queue.

    ``key`` is the breach's stable identity (``metric:rule:side``) and is unique,
    so a breach that persists across ticks updates its row instead of filing a
    duplicate every minute. The measurement columns are a snapshot of the
    detection that filed it — the row is the audit record of what ViberPit saw,
    so they are stored rather than recomputed on read.
    """

    __tablename__ = "triage_items"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    # Writer-side invariant: always set. Nullable + unique for the same reason
    # Initiative.slug is — reconcile must be able to ALTER-ADD it, and a unique
    # index over a nullable column permits many NULLs on both dialects.
    key: Mapped[str | None] = mapped_column(String, nullable=True, unique=True, index=True)
    metric: Mapped[str | None] = mapped_column(String, nullable=True)
    source: Mapped[str | None] = mapped_column(String, nullable=True)
    repo: Mapped[str | None] = mapped_column(String, nullable=True)
    # Detection snapshot: which rule fired, in which zone, on which side.
    rule: Mapped[str | None] = mapped_column(String, nullable=True)
    sigma: Mapped[int | None] = mapped_column(Integer, nullable=True)
    side: Mapped[str | None] = mapped_column(String, nullable=True)
    # The bands.yaml tier this breach selected, and what that tier does.
    tier: Mapped[str | None] = mapped_column(String, nullable=True)
    response: Mapped[str | None] = mapped_column(String, nullable=True)
    # Measurements (Float, not Numeric: these are display/diagnostic values, never
    # money, and both dialects round-trip a double identically).
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    baseline_mean: Mapped[float | None] = mapped_column(Float, nullable=True)
    baseline_stddev: Mapped[float | None] = mapped_column(Float, nullable=True)
    baseline_n: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Bucket label of the newest sample (a UTC date string, not a timestamp — it
    # names a bucket, and re-parsing it as an instant would imply a precision the
    # daily reduction does not have).
    observed_at: Mapped[str | None] = mapped_column(String, nullable=True)
    summary: Mapped[str | None] = mapped_column(String, nullable=True)
    # The points that fired the rule: [{"at": "...", "value": 1.0}, ...].
    evidence: Mapped[list | None] = mapped_column(JSON, nullable=True, default=None)
    # Disposition. Writer-side invariant: always set (TRIAGE_STATUSES).
    status: Mapped[str | None] = mapped_column(String, nullable=True, default="open",
                                               index=True)
    dismissed_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    scheduled_for: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None)
    # The 2σ diagnosis session, when one was spawned.
    session_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # Set once SDLC Intake adopts the item — the pointer that closes the loop back
    # into Phase 1. A slug (not an FK): Intake creates the Initiative row lazily on
    # its own tick, so the item names it before the row exists.
    initiative_slug: Mapped[str | None] = mapped_column(String, nullable=True)
    # How many times this breach has been re-observed while still open. Surfaced
    # in the queue so a human can tell a one-off from a week-long regression.
    occurrences: Mapped[int | None] = mapped_column(Integer, nullable=True, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


# ---------------------------------------------------------------------------
# PM product layer (design: docs/superpowers/specs/2026-08-31-pm-product-layer-design.md)
#
# Truth model is layered: GitHub owns work items (WorkItem is a disposable
# mirror), repo markdown owns feature definitions (Feature is an index row,
# like InitiativeArtifact), and these tables own ONLY what has no other home:
# relationships, the classification/score overlay, and AI triage proposals.
# Every non-key column is nullable so _reconcile_columns can ALTER-ADD it
# (same rule as the SDLC block above).
# ---------------------------------------------------------------------------

# Onboarding wizard states, in order (spec §5). Single source of truth.
PROJECT_ONBOARDING_STATES: tuple[str, ...] = (
    "registered", "syncing", "map_proposed", "map_merged", "classifying", "live")

# Typed project→project relationship kinds (spec §3).
PROJECT_EDGE_KINDS: tuple[str, ...] = ("depends_on", "deploys_via", "integrates_with")


class Project(Base):
    """One product under PM management. ``slug`` is the stable identity;
    repos attach via ProjectRepo (the primary repo hosts the feature docs)."""

    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    # Writer-side invariant: always set (nullable for reconcile, like Initiative.slug).
    slug: Mapped[str | None] = mapped_column(String, nullable=True, unique=True, index=True)
    # Slugs this product used to have, oldest first (server/pm/project_slugs.py).
    # Every FK is on `id`, so a rename is FK-safe — but a feature doc's `links:`
    # block names its target product by SLUG, from another repo, and
    # _pm_sync_apply_feature_plan rebuilds every outgoing edge from the docs on
    # each apply. Without these aliases a rename silently dropped each inbound
    # cross-product edge until a human edited the referring doc (#1881).
    # Nullable so reconcile ALTER-ADDs it on both dialects.
    former_slugs: Mapped[list | None] = mapped_column(JSON, nullable=True)
    name: Mapped[str | None] = mapped_column(String, nullable=True)
    description: Mapped[str | None] = mapped_column(String, nullable=True)
    status: Mapped[str | None] = mapped_column(String, nullable=True, default="active")
    portfolio_tags: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # First PROJECT_ONBOARDING_STATES entry; advanced by sync/onboarding flows.
    onboarding_state: Mapped[str | None] = mapped_column(
        String, nullable=True, default="registered")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)
    # The Backlog Runner's per-product policy (server/automations/product_policy.py):
    # dispatch mode, queue reach, in-flight cap/weight, attempt cap, session model. The
    # RAW validated blob or null ("never opted in" — effective_policy reads null as the
    # off-by-default schema). Nullable: not every product has one. none_as_null=True so
    # clearing it via None persists SQL NULL — not the JSON literal text 'null', which
    # reads back as a policy object and would make the seed's "has any product opted
    # in?" scan (and every `IS NOT NULL` filter over this column) answer yes for a
    # product that never did.
    automation_policy: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True), nullable=True)
    automation_policy_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    # Capacity governor (spec 2026-09-19 §4): the person's priority order. 1 = highest;
    # NULL = unranked (sorted after ranked products by created_at). Nullable so
    # reconcile ALTER-ADDs it on both dialects.
    priority_rank: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # pm_sync's current per-pass "could not parse" list for this product's primary
    # repo (issue #2166): [{"path": ..., "error": ...}, ...], or NULL when nothing
    # is skipped. Rewritten wholesale every `_feature_index` pass (see
    # server/pm/mirror_store.py:set_project_unindexed_docs) so a fixed doc clears
    # itself rather than accumulating stale entries. roadmap_health surfaces it —
    # before this, a skipped doc was invisible anywhere but the automation feed
    # and the process log. Nullable so reconcile ALTER-ADDs it on both dialects.
    unindexed_docs: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # pm_sync's current constitution governance status for this product's primary
    # repo (issue #2165): None ⇒ ratified (present, not a template, footer parses);
    # "missing" / "template" / "no_version_footer" ⇒ a Needs-you item, see
    # server/sdlc/constitution_status.classify_document. Rewritten every
    # `_governance_check` pass so a fixed constitution clears itself. Nullable so
    # reconcile ALTER-ADDs it on both dialects.
    constitution_status: Mapped[str | None] = mapped_column(String, nullable=True)


class ProjectRepo(Base):
    """A repo attached to a project, carrying that repo's sync state.

    ``backfill_cursor``/``backfill_done`` drive resumable history import;
    ``watermark`` is the incremental-sync high-water mark and advances ONLY
    after a fully successful pass (spec §4). ``sync_requested_at`` is the
    sync-now signal set by the API and cleared by the loop."""

    __tablename__ = "project_repos"
    __table_args__ = (UniqueConstraint("project_id", "repo", name="uq_project_repo"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    project_id: Mapped[str] = mapped_column(
        String, ForeignKey("projects.id"), nullable=True, index=True)
    repo: Mapped[str | None] = mapped_column(String, nullable=True)  # "owner/name"
    is_primary: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    backfill_cursor: Mapped[str | None] = mapped_column(String, nullable=True)
    # Which phase the cursor belongs to: "issues" then "prs" (backfill order).
    backfill_phase: Mapped[str | None] = mapped_column(String, nullable=True, default="issues")
    backfill_done: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    watermark: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sync_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    # Repo lifecycle: a retired repo is kept (history, moved-ref map) but leaves every
    # queue, sync and clone path. ``superseded_by`` names the "owner/name" that replaced it.
    retired_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    retired_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    superseded_by: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)


class ProjectEdge(Base):
    """Typed project→project relationship (spec §3): depends_on | deploys_via |
    integrates_with, with an optional free-text note."""

    __tablename__ = "project_edges"
    __table_args__ = (
        UniqueConstraint("src_project_id", "dst_project_id", "kind", name="uq_project_edge"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    src_project_id: Mapped[str] = mapped_column(
        String, ForeignKey("projects.id"), nullable=True, index=True)
    dst_project_id: Mapped[str] = mapped_column(
        String, ForeignKey("projects.id"), nullable=True, index=True)
    kind: Mapped[str | None] = mapped_column(String, nullable=True)  # PROJECT_EDGE_KINDS
    note: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)


# Feature lifecycle (spec §3, "feature doc convention").
FEATURE_LIFECYCLE_STATES: tuple[str, ...] = (
    "proposed", "discovery", "delivering", "live", "sunset")

# Feature→feature relationship kinds (cross-project allowed).
FEATURE_LINK_KINDS: tuple[str, ...] = ("powered_by", "integrates_with")

# Feature→repo-path evidence kinds (#2162): the doc's `code:`/`tests:`/`specs:`/
# `adrs:` frontmatter lists, indexed into FeatureEvidence. Distinct from
# FEATURE_LINK_KINDS on purpose — `links:` keeps its feature-to-feature meaning.
FEATURE_EVIDENCE_KINDS: tuple[str, ...] = ("code", "tests", "specs", "adrs")

WORK_ITEM_KINDS: tuple[str, ...] = ("issue", "pr")

# Approved-overlay triage states on WorkItem (proposals live in TriageProposal).
# ``needs_human`` was removed by spec 2026-09-18: "held" is now the hold columns
# below, not a triage state.
WORK_ITEM_TRIAGE_STATES: tuple[str, ...] = ("unclassified", "proposed", "classified")

# Why a work item is held (spec 2026-09-18 §3). ``owner_action``, a pending
# ``decision`` and ``owner_evidence`` render as "Needs you"; ``evidence`` (an agent's
# investigate-first park) and ``stronger_model`` exit on their own.
# ``owner_evidence`` (#3113): only the owner can supply proof the work is done (a
# check on a real device, a legal record); its request lives in ``hold_detail``.
HOLD_KINDS: tuple[str, ...] = ("evidence", "stronger_model", "decision", "owner_action",
                               "owner_evidence")

# The accept/reject lifecycle every proposal kind shares: a MaterializationProposal
# (spec 003 §7b) and a DecisionProposal (spec 2026-09-18 §6) live on exactly these
# three — one proposal vocabulary, not one per proposal kind (constitution VI).
PROPOSAL_DECISION_STATUSES: tuple[str, ...] = ("pending", "accepted", "rejected")

# A TriageProposal adds ``dismissed`` (#2683): "there is no decision to make here"
# — bot output, an item closed while it waited. Unlike ``rejected`` it parks the
# work item under NO hold (server/pm/triage_accept.py:apply_dismiss).
TRIAGE_PROPOSAL_STATUSES: tuple[str, ...] = (*PROPOSAL_DECISION_STATUSES, "dismissed")

# Spec 2026-09-18 §6 names the DecisionProposal lifecycle in its own right, and the
# service/route code reads better saying so — but it is the SAME vocabulary, so this
# is an ALIAS, never a second spelling of the three strings (constitution VI).
DECISION_PROPOSAL_STATUSES: tuple[str, ...] = PROPOSAL_DECISION_STATUSES


class Feature(Base):
    """Index row for one ``docs/product/features/<slug>.md`` in the project's
    primary repo. Truth is the merged markdown: ``commit_sha`` is stamped by
    sync once the doc is on the default branch (NULL while only proposed) —
    the InitiativeArtifact pointer pattern. ``orphaned`` marks a doc that
    disappeared from the repo (row kept so FeatureLinks never dangle)."""

    __tablename__ = "features"
    __table_args__ = (UniqueConstraint("project_id", "slug", name="uq_feature_slug"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    project_id: Mapped[str] = mapped_column(
        String, ForeignKey("projects.id"), nullable=True, index=True)
    # Capability tree (roadmap spec D2): one parent per capability, from the doc's
    # `parent:` frontmatter. NULL = root. Cycles are broken at index time.
    parent_feature_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("features.id"), nullable=True, index=True)
    slug: Mapped[str | None] = mapped_column(String, nullable=True)
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    state: Mapped[str | None] = mapped_column(String, nullable=True)  # FEATURE_LIFECYCLE_STATES
    summary: Mapped[str | None] = mapped_column(String, nullable=True)
    # `labels:` frontmatter — GitHub labels that route a work item onto this
    # capability mechanically (pm-triage's auto-link pass), so bot-filed issues
    # (`flaky`, `forced-deploy-audit`, …) never reach the classifier and never
    # cluster into a proposed capability. The doc owns the rule; this mirrors it.
    # none_as_null so an explicit None is SQL NULL and `route_labels IS NOT NULL`
    # means "routes something."
    route_labels: Mapped[list | None] = mapped_column(
        JSON(none_as_null=True), nullable=True, default=None)
    # `personas:` frontmatter (issue #2164) — the doc's declared persona slugs
    # verbatim, mirroring `route_labels`: a raw mirror of what the doc says,
    # not the resolved graph. `PersonaFeature` (below) is the resolved graph —
    # only slugs that matched a live Persona row at apply time. Declared-but-
    # unresolved is what `roadmap_health`'s `unlinked_personas` surfaces.
    persona_slugs: Mapped[list | None] = mapped_column(
        JSON(none_as_null=True), nullable=True, default=None)
    repo_path: Mapped[str | None] = mapped_column(String, nullable=True)
    commit_sha: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    pr_number: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    pr_url: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    orphaned: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    # When the doc itself last changed on the default branch (#2162) — the
    # proxy for "when was `state` last asserted", compared against the newest
    # linked spec by roadmap health. NULL = unknown (no clone-backed read yet).
    doc_committed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class FeatureEvidence(Base):
    """One repo path a capability cites as evidence (#2162), from the doc's
    `code:`/`tests:`/`specs:`/`adrs:` frontmatter. REWRITTEN on every index
    apply — the doc is truth. ``missing`` / ``last_commit_at`` are resolved by
    pm-sync against the default-branch tree; NULL means "not resolved" (a read
    with no local clone), never "exists"."""

    __tablename__ = "feature_evidence"
    __table_args__ = (
        UniqueConstraint("feature_id", "kind", "path", name="uq_feature_evidence"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    feature_id: Mapped[str] = mapped_column(
        String, ForeignKey("features.id"), nullable=True, index=True)
    kind: Mapped[str | None] = mapped_column(String, nullable=True)  # FEATURE_EVIDENCE_KINDS
    path: Mapped[str | None] = mapped_column(String, nullable=True)
    missing: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    last_commit_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)


class FeatureLink(Base):
    """Feature→feature edge (spec §3): powered_by | integrates_with."""

    __tablename__ = "feature_links"
    __table_args__ = (
        UniqueConstraint("src_feature_id", "dst_feature_id", "kind", name="uq_feature_link"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    src_feature_id: Mapped[str] = mapped_column(
        String, ForeignKey("features.id"), nullable=True, index=True)
    dst_feature_id: Mapped[str] = mapped_column(
        String, ForeignKey("features.id"), nullable=True, index=True)
    kind: Mapped[str | None] = mapped_column(String, nullable=True)  # FEATURE_LINK_KINDS
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)


class Persona(Base):
    """Index row for one ``docs/product/personas/<slug>.md`` (issue #2164):
    the identity a capability's `personas:` frontmatter cites and a spec's
    acceptance criteria can name. Default-branch-only — unlike Feature there
    is no map-changes-branch PR-proposal flow and no evidence citation; a
    persona is an identity doc, not a code capability. ``orphaned`` marks a
    doc that disappeared from the repo (row kept so PersonaFeature links never
    dangle, same as Feature/orphaned)."""

    __tablename__ = "personas"
    __table_args__ = (UniqueConstraint("project_id", "slug", name="uq_persona_slug"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    project_id: Mapped[str] = mapped_column(
        String, ForeignKey("projects.id"), nullable=True, index=True)
    slug: Mapped[str | None] = mapped_column(String, nullable=True)
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    role: Mapped[str | None] = mapped_column(String, nullable=True)
    age_band: Mapped[str | None] = mapped_column(String, nullable=True)
    tier: Mapped[str | None] = mapped_column(String, nullable=True)
    summary: Mapped[str | None] = mapped_column(String, nullable=True)
    repo_path: Mapped[str | None] = mapped_column(String, nullable=True)
    orphaned: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class PersonaFeature(Base):
    """Resolved persona→capability edge (issue #2164): a capability's
    `personas:` frontmatter slug that matched a live Persona row in the same
    project at the last pm-sync apply. REWRITTEN on every feature-plan apply,
    same as FeatureEvidence/FeatureLink — the docs are truth. First
    consumers: steiner385/viberpit#2446 (roadmap filter), #2447 (spec-prompt
    injection)."""

    __tablename__ = "persona_features"
    __table_args__ = (
        UniqueConstraint("persona_id", "feature_id", name="uq_persona_feature"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    persona_id: Mapped[str] = mapped_column(
        String, ForeignKey("personas.id"), nullable=True, index=True)
    feature_id: Mapped[str] = mapped_column(
        String, ForeignKey("features.id"), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)


FEATURE_MAP_CHANGE_STATUSES: tuple[str, ...] = ("open", "merged", "abandoned")


class FeatureMapChange(Base):
    """The pointer to a product's ViberPit-owned map-changes branch/PR (roadmap
    spec §9): ``pm/map-changes-<slug>`` in the primary repo. Branch content is
    truth; this row only says where it is and what GitHub last said about it.
    At most one ``open`` row per project — enforced by the service's lookup, not
    a partial index (SQLite's reconcile path cannot add one)."""

    __tablename__ = "feature_map_changes"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    project_id: Mapped[str] = mapped_column(
        String, ForeignKey("projects.id"), nullable=True, index=True)
    repo: Mapped[str | None] = mapped_column(String, nullable=True)
    branch: Mapped[str | None] = mapped_column(String, nullable=True)
    pr_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pr_url: Mapped[str | None] = mapped_column(String, nullable=True)
    status: Mapped[str | None] = mapped_column(String, nullable=True, default="open")
    head_sha: Mapped[str | None] = mapped_column(String, nullable=True)
    # GitHub's mergeable_state, folded to the two facts the UI acts on (§9:
    # "offers Rebase when it is behind"; "conflicts … surface as a Banner").
    behind: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    conflicting: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    opened_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    merged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class WorkItem(Base):
    """Read-only mirror of one GitHub issue or PR, plus the ViberPit-owned
    overlay. Mirror columns are disposable (rebuildable by re-sync); overlay
    columns (feature_id, scores, triage_state) are the approved truth ViberPit
    owns. Keyed by (repo, number, kind) so a dropped-and-resynced mirror keeps
    the same identity."""

    __tablename__ = "work_items"
    __table_args__ = (
        UniqueConstraint("repo", "number", "kind", name="uq_work_item_identity"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    # --- mirror (GitHub truth) ---
    repo: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    kind: Mapped[str | None] = mapped_column(String, nullable=True)  # WORK_ITEM_KINDS
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    body: Mapped[str | None] = mapped_column(String, nullable=True)
    state: Mapped[str | None] = mapped_column(String, nullable=True)  # open|closed|merged
    labels: Mapped[list | None] = mapped_column(JSON, nullable=True)
    author: Mapped[str | None] = mapped_column(String, nullable=True)
    # Immutable GitHub databaseId of a User author; NULL for Bots, ghost/deleted accounts
    # and rows not yet re-synced. The trusted-author gate keys on it (a login is mutable).
    author_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    url: Mapped[str | None] = mapped_column(String, nullable=True)
    # GitHub GraphQL node id (e.g. "I_kwDO..."), used by the reconciler for
    # addProjectV2ItemById content ids and addBlockedBy mutations (spec 003 Phase B).
    gh_node_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    # PR→issue closing references (list of ints), from closingIssuesReferences.
    linked_issue_numbers: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # GitHub assignee logins; an assigned item is never queue-eligible (spec 003 §7a, C-5).
    assignees: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # --- spec 003 overlay (epic hierarchy + projects v2 mirror) ---
    parent_work_item_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("work_items.id"), nullable=True, index=True)
    is_epic: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    gh_created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    gh_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True)
    gh_closed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    # The newest comment by a USER (not a Bot/App) among the issue's recent comments
    # (#2683): part of the "material change" identity that re-arms an issue a
    # session found needed no PR (``server/pm/outcomes.py:material_fingerprint``).
    # NULL for a PR, an issue with no human comment, or a row synced before it.
    last_human_comment_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    # When the issue was last REOPENED (its newest ReopenedEvent), #2683 review: a
    # reopen after a not-needed verdict lifts the suppression. NULL for a PR, an
    # issue never reopened, or a row synced before it.
    last_reopened_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    # Session ids named by ownership markers in the issue's recent comments (#3152); the
    # body's own markers are read from ``body``. NULL until the row is re-synced.
    comment_owner_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    # --- overlay (ViberPit truth) ---
    feature_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("features.id"), nullable=True, index=True)
    reach: Mapped[int | None] = mapped_column(Integer, nullable=True)
    impact: Mapped[int | None] = mapped_column(Integer, nullable=True)
    effort: Mapped[int | None] = mapped_column(Integer, nullable=True)
    confidence: Mapped[int | None] = mapped_column(Integer, nullable=True)
    triage_state: Mapped[str | None] = mapped_column(
        String, nullable=True, default="unclassified", index=True)
    classified_by: Mapped[str | None] = mapped_column(String, nullable=True)
    classified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    # --- hold (spec 2026-09-18 §3): why the item is parked, by whom, since when ---
    hold_kind: Mapped[str | None] = mapped_column(String, nullable=True, index=True)  # HOLD_KINDS
    hold_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    hold_by: Mapped[str | None] = mapped_column(String, nullable=True)  # actor string, holds.py
    hold_set_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    # body_fingerprint at hold time; a differing current fingerprint is the
    # "issue body edit" release signal for an owner_action hold (spec §7).
    hold_fingerprint: Mapped[str | None] = mapped_column(String, nullable=True)
    # Structured detail of the hold, by kind — today only ``owner_evidence`` (#3113):
    # ``holds.EvidenceRequest``'s wire shape (what evidence, where, precondition,
    # reminder schedule). NULL for every other kind; cleared with the hold.
    hold_detail: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


# ---------------------------------------------------------------------------
# spec 003 — Phase A: GitHub Projects v2 read-only mirror
# ---------------------------------------------------------------------------

# ``order`` is legacy: sibling-order edges are no longer derived (#3157), and the
# mirror deactivates any surviving rows on its next pass. Kept so those persisted
# rows still validate.
DEP_SOURCES = ("native", "prose", "order")


class GhProject(Base):
    """Read-only mirror of one GitHub Projects v2 board (one per product — spec 003 D3)."""

    __tablename__ = "gh_projects"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    project_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("projects.id"), nullable=True, index=True)
    gh_project_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    gh_node_id: Mapped[str | None] = mapped_column(String, nullable=True, unique=True)
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    field_cache: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    watermark: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class GhProjectItem(Base):
    """Read-only mirror of one Projects v2 item; substrate of the global queue (spec 003 §5)."""

    __tablename__ = "gh_project_items"
    __table_args__ = (
        UniqueConstraint("gh_project_id", "gh_item_node_id", name="uq_gh_project_item"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    gh_project_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("gh_projects.id"), nullable=True, index=True)
    work_item_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("work_items.id"), nullable=True, index=True)
    gh_item_node_id: Mapped[str | None] = mapped_column(String, nullable=True)
    status: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    stage: Mapped[str | None] = mapped_column(String, nullable=True)
    gh_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class WorkItemDep(Base):
    """One observed dependency edge; ``source`` records provenance (spec 003 §5)."""

    __tablename__ = "work_item_deps"
    __table_args__ = (
        UniqueConstraint("src_ref", "dst_ref", "source", name="uq_work_item_dep"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    src_work_item_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("work_items.id"), nullable=True, index=True)
    dst_work_item_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("work_items.id"), nullable=True, index=True)
    src_ref: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    dst_ref: Mapped[str | None] = mapped_column(String, nullable=True)
    source: Mapped[str | None] = mapped_column(String, nullable=True)  # DEP_SOURCES
    active: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class MovedIssueRef(Base):
    """An issue that moved between repos (``old_ref`` -> ``new_ref``, both
    "owner/name#N"). ``migration`` records the outcome of re-pointing local state
    (null until migrated; ``{"status": "pending"}`` while the new work item is unmirrored)."""

    __tablename__ = "moved_issue_refs"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    project_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("projects.id"), nullable=True, index=True)
    old_ref: Mapped[str | None] = mapped_column(String, nullable=True, unique=True, index=True)
    new_ref: Mapped[str | None] = mapped_column(String, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=_utcnow)
    migrated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    migration: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class GhWriteJournal(Base):
    """Write-ahead journal for reconciler mutations (spec 003 §6). Written from Phase B on;
    the schema lands with the rest of the mirror so migration 0018 is the complete record."""

    __tablename__ = "gh_write_journal"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    target_node_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    field: Mapped[str | None] = mapped_column(String, nullable=True)
    old_value: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    new_value: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Indexed: every planned mutation is looked up by key each cycle (parked? failed
    # before? already dry-run journaled?), so the journal is read far more than written.
    mutation_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    initiated_by: Mapped[str | None] = mapped_column(String, nullable=True)
    # Groups journal rows written by the same reconciler pass (spec 003 Phase B),
    # so a batch's mutations can be queried/retried/audited together.
    batch_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    applied: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class TriageProposal(Base):
    """One AI classification proposal awaiting the human gate (spec §3).
    ``proposed_feature_id`` is NULL for a ``no_fit`` answer, which instead
    carries ``no_fit_suggestion`` (the suggested new-feature name). Accepting
    copies values onto the WorkItem overlay; this row remains as audit."""

    __tablename__ = "triage_proposals"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    work_item_id: Mapped[str] = mapped_column(
        String, ForeignKey("work_items.id"), nullable=True, index=True)
    proposed_feature_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("features.id"), nullable=True)
    no_fit_suggestion: Mapped[str | None] = mapped_column(String, nullable=True)
    reach: Mapped[int | None] = mapped_column(Integer, nullable=True)
    impact: Mapped[int | None] = mapped_column(Integer, nullable=True)
    effort: Mapped[int | None] = mapped_column(Integer, nullable=True)
    confidence: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rationale: Mapped[str | None] = mapped_column(String, nullable=True)
    confidence_level: Mapped[str | None] = mapped_column(String, nullable=True)  # low|medium|high
    status: Mapped[str | None] = mapped_column(
        String, nullable=True, default="pending", index=True)  # TRIAGE_PROPOSAL_STATUSES
    session_id: Mapped[str | None] = mapped_column(String, nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    # Pre-resolution overlay of the work item (featureId, reach, impact, effort,
    # confidence, triageState, classifiedBy, classifiedAt), written by accept and
    # reject so `POST /triage/{id}/undo` can put it back (finish-line row 3).
    # Nullable so reconcile ALTER-ADDs it on both dialects; NULL = there is
    # nothing to restore (a decision taken before this column existed, or one
    # already undone) → undo answers 409 no_snapshot, which it checks BEFORE the
    # undo window so a pre-migration row reports the specific reason.
    undo_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    # Repository-verified map disposition belongs to the proposal, never the
    # disposable session. Inputs are fingerprinted so edited work is eligible again.
    map_resolution: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    # Set by POST /triage/{id}/undo when the decision being undone was the PM
    # Triage loop's auto-accept (spec 2026-09-12 product automation policy §8):
    # a human undid the machine once, so the loop never auto-accepts this
    # proposal again. Nullable so reconcile ALTER-ADDs it on both dialects;
    # NULL/False = eligible.
    auto_undone: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)


class DecisionProposal(Base):
    """One product decision a coding session could not take on its own (spec
    2026-09-18 §6): the options it drafted, the one it recommends, and why.

    Written together with the work item's ``decision`` hold by the ONE writer,
    ``server/pm/decisions.py:propose``. Accepting records ``chosen_key`` and
    clears that hold (the only path that may); rejecting parks the item as
    ``owner_action`` instead. The row survives either way as the audit of what
    was offered, and the accepted one is the text the next implement run carries
    verbatim (``decisions.accepted_text_for_refs``).

    Column conventions deliberately mirror :class:`TriageProposal` — str-uuid PK,
    ``DateTime(timezone=True)`` + ``_utcnow`` (never ``func.now()``), nullable
    JSON — because the inbox reads the two proposal tables side by side, and
    because ``init_db``'s reconcile can only ALTER-ADD nullable columns: apart
    from the PK and ``created_at`` (which has a Python default), everything here
    is nullable so a later column can follow the same path.
    """

    __tablename__ = "decision_proposals"

    # "One pending decision per item" is an invariant, not a convention: two
    # concurrent proposers (two sessions, or the session tool and the route) can
    # both pass ``decisions.propose``'s SELECT check inside their own transaction
    # and both insert, leaving the item with two live cards and no way to propose
    # again until both are resolved. A PARTIAL unique index makes the database the
    # arbiter; the SELECT stays because it is what produces the friendly
    # ``DecisionConflict`` message instead of an IntegrityError. Resolved rows are
    # deliberately outside the index — an issue may be decided many times.
    __table_args__ = (
        Index("ux_decision_proposals_pending", "work_item_id", unique=True,
              sqlite_where=text("status = 'pending'"),
              postgresql_where=text("status = 'pending'")),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    work_item_id: Mapped[str] = mapped_column(
        String, ForeignKey("work_items.id"), nullable=True, index=True)
    # The coding session that proposed it, when one did — derived from the actor
    # (``session:<id>``) by ``decisions.propose`` so the two can never disagree.
    session_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # [{"key": str, "label": str, "detail": str | None}] — 2..6 entries, keys unique.
    # Validated on the way in by ``decisions.propose``; stored as given after that,
    # since the accepted option's label/detail is quoted verbatim into the prompt.
    options: Mapped[list | None] = mapped_column(JSON, nullable=True)
    recommended_key: Mapped[str | None] = mapped_column(String, nullable=True)
    rationale: Mapped[str | None] = mapped_column(String, nullable=True)
    # The option the human picked; NULL until accepted (and on a rejected row).
    chosen_key: Mapped[str | None] = mapped_column(String, nullable=True)
    status: Mapped[str | None] = mapped_column(
        String, nullable=True, default="pending", index=True)  # DECISION_PROPOSAL_STATUSES
    # Actor strings in the ``server/pm/holds.py`` vocabulary (``session:<id>``,
    # ``assistant:<identity>``, a Tailscale login, ``lan@local``).
    proposed_by: Mapped[str | None] = mapped_column(String, nullable=True)
    resolved_by: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)


#: An owner recommendation's lifecycle (design 2026-10-14 §2): ``pending`` until a
#: person applies or dismisses it, ``superseded`` once the condition behind it no
#: longer holds, ``failed`` when applying it was refused.
OWNER_RECOMMENDATION_STATUSES: tuple[str, ...] = (
    "pending", "applied", "dismissed", "superseded", "failed")


class OwnerRecommendation(Base):
    """One needs-you hygiene action (``server/pm/hygiene.py``) the machine would take
    but a ``cautious`` product leaves to its owner (design 2026-10-14 §2): applied in
    one click through the same executor the loop uses, or dismissed.

    At most one PENDING row per ``(project_id, rule, target_ref, action)``, enforced in
    code by the single writer (``needs_you_hygiene.upsert_recommendation``) under the
    loop's lock — a plain index serves the lookup, because a partial unique index
    would differ between SQLite and Postgres for one primary-only writer."""

    __tablename__ = "owner_recommendations"
    __table_args__ = (
        Index("ix_owner_recommendations_lookup", "project_id", "status", "rule",
              "target_ref"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    project_id: Mapped[str] = mapped_column(String, nullable=False)
    rule: Mapped[str] = mapped_column(String, nullable=False)
    target_ref: Mapped[str] = mapped_column(String, nullable=False)
    work_item_id: Mapped[str | None] = mapped_column(String, nullable=True)
    action: Mapped[str] = mapped_column(String, nullable=False)
    detail: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    evidence: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(  # OWNER_RECOMMENDATION_STATUSES
        String, nullable=False, default="pending", server_default="pending")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    resolved_by: Mapped[str | None] = mapped_column(String, nullable=True)


class AttentionSample(Base):
    """One product's needs-you count at a moment (design 2026-10-14 §2 "Metric"):
    the same count the Products map shows (``pm_tree.product_attention_counts``),
    plus its waiting counters, written at most hourly by the needs-you hygiene loop
    so the burden's trend is visible (``GET /api/pm/attention/history``)."""

    __tablename__ = "attention_samples"
    __table_args__ = (
        Index("ix_attention_samples_project_sampled", "project_id", "sampled_at"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    project_id: Mapped[str] = mapped_column(String, nullable=False)
    sampled_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    needs_you: Mapped[int] = mapped_column(Integer, nullable=False)
    # {waiting key: n} — ``attention.WAITING_KEYS``.
    waiting: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class MilestoneLadder(Base):
    """One product's release-milestone ladder (spec 2026-11-05 §7): the parsed
    definition file cached at ``source_sha``. At most one per product.
    ``refresh_requested_at`` is a watermark like ``ProjectRepo.sync_requested_at``."""

    __tablename__ = "milestone_ladders"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    project_id: Mapped[str] = mapped_column(
        String, ForeignKey("projects.id"), nullable=False, unique=True)
    source_path: Mapped[str | None] = mapped_column(String, nullable=True)
    source_sha: Mapped[str | None] = mapped_column(String, nullable=True)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    spec_path: Mapped[str | None] = mapped_column(String, nullable=True)
    definition: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    parse_error: Mapped[str | None] = mapped_column(String, nullable=True)
    parse_error_sha: Mapped[str | None] = mapped_column(String, nullable=True)
    refresh_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)


class Milestone(Base):
    """One rung of a ladder. ``removed_at`` marks a rung that left the definition
    file (row kept for history)."""

    __tablename__ = "milestones"
    __table_args__ = (UniqueConstraint("ladder_id", "key", name="uq_milestone_key"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    ladder_id: Mapped[str] = mapped_column(
        String, ForeignKey("milestone_ladders.id"), nullable=False, index=True)
    key: Mapped[str] = mapped_column(String, nullable=False)
    ordinal: Mapped[int | None] = mapped_column(Integer, nullable=True)
    name: Mapped[str | None] = mapped_column(String, nullable=True)
    label: Mapped[str | None] = mapped_column(String, nullable=True)
    audience: Mapped[str | None] = mapped_column(String, nullable=True)
    platforms: Mapped[list | None] = mapped_column(JSON, nullable=True)
    epics: Mapped[list | None] = mapped_column(JSON, nullable=True)
    refs: Mapped[list | None] = mapped_column(JSON, nullable=True)
    gate: Mapped[list | None] = mapped_column(JSON, nullable=True)
    state: Mapped[str | None] = mapped_column(String, nullable=True)
    entered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    exited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    exit_override: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status_note: Mapped[str | None] = mapped_column(String, nullable=True)
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MilestoneMeasurement(Base):
    """One cached reading. ``scope`` is a milestone key, ``numbers``, or
    ``leaves:<milestone key>`` (the leaf list: ``key="leaves"``, ``value`` =
    ``{done, total, items: [{repo, number, title, url, state, prs}]}``)."""

    __tablename__ = "milestone_measurements"
    __table_args__ = (
        UniqueConstraint("ladder_id", "scope", "key", name="uq_milestone_measurement"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    ladder_id: Mapped[str] = mapped_column(
        String, ForeignKey("milestone_ladders.id"), nullable=False, index=True)
    scope: Mapped[str] = mapped_column(String, nullable=False)
    key: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str | None] = mapped_column(String, nullable=True)
    value: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    target: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    measured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    source_url: Mapped[str | None] = mapped_column(String, nullable=True)
    manual_by: Mapped[str | None] = mapped_column(String, nullable=True)
    manual_evidence: Mapped[str | None] = mapped_column(String, nullable=True)
    manual_url: Mapped[str | None] = mapped_column(String, nullable=True)


class MilestoneNote(Base):
    """An owner decision or owner ask on a ladder (spec 2026-11-05). ``milestone_key``
    NULL means ladder-wide. ``kind`` is ``decision`` (status ``locked | proposed |
    superseded``) or ``ask`` (status ``open | done | dropped``); ``ref`` is a short
    handle such as ``D4``."""

    __tablename__ = "milestone_notes"
    __table_args__ = (Index("ix_milestone_notes_kind_status", "ladder_id", "kind", "status"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    ladder_id: Mapped[str] = mapped_column(
        String, ForeignKey("milestone_ladders.id"), nullable=False, index=True)
    milestone_key: Mapped[str | None] = mapped_column(String, nullable=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    ref: Mapped[str | None] = mapped_column(String, nullable=True)
    text: Mapped[str | None] = mapped_column(String, nullable=True)
    url: Mapped[str | None] = mapped_column(String, nullable=True)
    status: Mapped[str | None] = mapped_column(String, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)
    resolved_by: Mapped[str | None] = mapped_column(String, nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MaterializationProposal(Base):
    """One proposed decomposition of a merged plan, awaiting the human gate
    (spec 003 §7b). ``payload`` is the parsed `materialize.Decomposition`
    (epic_title / epic_body / tasks[title, body, depends_on]); accepting it
    creates the epic, its sub-issues and the blocked-by chain through the
    journal, and this row remains as audit. Same pending→accepted/rejected
    lifecycle as TriageProposal — see PROPOSAL_DECISION_STATUSES."""

    __tablename__ = "materialization_proposals"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    initiative_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("initiatives.id"), nullable=True, index=True)
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    status: Mapped[str | None] = mapped_column(
        String, nullable=True, default="pending", index=True)  # PROPOSAL_DECISION_STATUSES
    session_id: Mapped[str | None] = mapped_column(String, nullable=True)
    rationale: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)


class InitiativeFeature(Base):
    """Which capabilities an initiative creates or changes (roadmap spec §10)."""

    __tablename__ = "initiative_features"
    __table_args__ = (
        UniqueConstraint("initiative_id", "feature_id", name="uq_initiative_feature"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    initiative_id: Mapped[str] = mapped_column(
        String, ForeignKey("initiatives.id"), nullable=True, index=True)
    feature_id: Mapped[str] = mapped_column(
        String, ForeignKey("features.id"), nullable=True, index=True)
    # The capability an initiative lives under in the tree; the others it touches
    # render as link chips. Exactly one row per initiative should be primary.
    is_primary: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow)


class WebVitalSample(Base):
    """One field Core Web Vitals measurement from one real page load (#1411).

    Written by `POST /api/web-vitals`, read by `GET /api/web-vitals/summary`,
    which turns rows into the p75s the issue's targets are stated in
    (`server/obs/web_vitals.py` owns the thresholds and the arithmetic).

    ## What is deliberately not a column

    No URL, no identity, no session id, no account name, no User-Agent. #1411
    requires it, and the table shape is where that promise is actually kept: a
    field nobody added cannot be filled in by a later careless writer. `route` is
    a route SHAPE (`/sessions/:id`) computed in the browser by `obs/routeTemplate`
    and re-scrubbed on arrival; `browser` is a family (`safari`) derived from the
    request's UA header and discarded; `client_id` is a random per-page-load
    value that lets the five samples of one load be told apart from five loads,
    and outlives neither.

    Every column is nullable so `_reconcile_columns` can ALTER-ADD the table on
    both dialects; every timestamp is naive UTC (server/db/clock.py)."""

    __tablename__ = "web_vital_samples"
    __table_args__ = (
        # The summary is always "this metric, over this window", so the window
        # bound leads and the metric follows.
        Index("ix_web_vital_samples_created_metric", "created_at", "metric"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    # LCP | INP | CLS | TTFB | FCP — validated against WEB_VITAL_METRICS at ingest.
    metric: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    # Milliseconds for every metric except CLS, which is unitless.
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Route SHAPE, never a URL: '/sessions/:id', not '/sessions/<uuid>'.
    route: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    # phone | tablet | desktop | wide — the app's own width tiers (shell/useViewport).
    device: Mapped[str | None] = mapped_column(String, nullable=True)
    # safari | chrome | firefox | edge | opera | other | unknown.
    browser: Mapped[str | None] = mapped_column(String, nullable=True)
    # navigate | reload | back-forward | prerender | restore, from the Navigation
    # Timing API. A warm back-forward load is a different experience from a cold
    # one and pooling them hides both.
    nav_type: Mapped[str | None] = mapped_column(String, nullable=True)
    # The build sha the sample was taken on, so a regression can be attributed.
    app_version: Mapped[str | None] = mapped_column(String, nullable=True)
    client_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # #1411's "record optional chunk loads": JS fetched after load, i.e. the code
    # route splitting moved off the critical path. Counted so that "no lazy
    # chunks" and "lazy chunks of zero bytes" stay distinguishable.
    lazy_chunks: Mapped[int | None] = mapped_column(Integer, nullable=True)
    lazy_chunk_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, index=True,
        default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))


class QuickReplyProfile(Base):
    """Bounded, newly observed personal replies and their last successful curation."""

    __tablename__ = "quick_reply_profiles"

    identity: Mapped[str] = mapped_column(String(320), primary_key=True)
    samples: Mapped[list] = mapped_column(JSON, default=list)
    replies: Mapped[list] = mapped_column(JSON, default=list)
    attempted_at: Mapped[float] = mapped_column(Float, default=0.0)
    curated_at: Mapped[float] = mapped_column(Float, default=0.0)
