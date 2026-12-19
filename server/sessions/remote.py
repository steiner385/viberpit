"""Edge-side proxy that drives a SessionOrchestrator living in the session daemon.

Methods are async (they await RPC) even where the in-process orchestrator method
is sync; reconciling that with the sync API callers is an A2.2 concern. A2.1 wires
the vertical-slice methods only.
"""
import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from viberpit.quota import QuotaSnapshot
from server.assistant.context import PromptContext
from server.ipc.client import DaemonError, DaemonUnavailable, reconstruct_create_session_error
from server.sessions.commands.catalog import app_command_refusal, app_only_command
from server.sessions.facade import rpc_deadline
from server.sessions.engine import (
    EFFORT_UNCHANGED,
    AgentEngine,
    AgentEngineUnavailable,
    _EffortUnchanged,
    parse_agent_engine,
)
from server.sessions.orchestrator import (DRIVER_RELEASE_WAIT_S, DRIVER_SWAP_TIMEOUT_S,
                                          ModelBlockedError)
from server.sessions.rewind import REWIND_CODES, REWIND_CONTROL_TIMEOUT_S, RewindError
from server.sessions.flag_settings import SETTINGS_CODES, SettingsError
from server.sessions import worktree_files
from server.sessions import (dev_servers, memory_files, remote_control, sandbox,
                             worktree_controls)

if TYPE_CHECKING:
    from server.github.pr_status import PipelinePr
    from server.pm.onboarding import ProjectOnboardingView
from server.github.pr_status import PullRequestInfo
from server.sessions.types import SessionRecord, SYSTEM_IDENTITY

log = logging.getLogger(__name__)

# Usage is served from the daemon's poller cache — a cheap read. Bound it tightly
# so a wedged/slow daemon degrades one account to "unknown" fast instead of tying
# up the edge for the 30s client default (incident 2026-07-02).
# Default only: GET /api/accounts passes its own USAGE_FETCH_TIMEOUT down through
# call_with_deadline, so there is exactly ONE deadline on that path rather than a
# nested pair that could fire in the wrong order.
USAGE_RPC_TIMEOUT = 3.0

# The opposite extreme: every RPC that runs the clone→worktree→spawn pipeline INLINE
# inside the daemon — create_session for a user, automation_consolidate /
# automation_trigger / backlog_runner_dispatch for automations — legitimately takes
# longer than the 30s client default (a healthy fetch + model pick + worktree create +
# claude start; 12–41s observed for automations, see pr_doctor_jobs). Without
# headroom the edge times out and 503s a spawn the daemon actually completes — and a
# retry then makes a second one. #567 fixed that for the automation calls; the user
# create was left on the default, so on 2026-09-07 the edge gave up at 30s, the
# daemon's session row landed 2s later, and the user's retry spawned a duplicate for
# the same prompt. ONE budget for every spawn-shaped call, bound well above the worst
# case (the origin-only fetch and the assess_model timeout already cap it).
SPAWN_RPC_TIMEOUT = 90.0

# Worktree reads on the owning daemon: the session diff (D-4) runs several sequential
# git calls, the D-7 file list a worktree probe plus one streamed, capped
# ``git ls-files`` — each bounded at 30s by viberpit.worktree_diff — so a slow worktree
# can outlast the 30s client default. They are reads: timing out only costs a retry.
WORKTREE_RPC_TIMEOUT = 90.0

# D-18 detection on the owning daemon: one /proc pass and a round of 1 s probes, polled
# while the Browser tab is open — well under the 30s client default.
DEV_SERVERS_RPC_TIMEOUT = 10.0

# D-19 worktree controls on the owning daemon. Discard: a swap waited out
# (DRIVER_SWAP_TIMEOUT_S), the recovery snapshot's git calls (each bounded at 60 s by
# viberpit.worktrees; ~8 on the worst path), the driver close (DRIVER_RELEASE_WAIT_S)
# and the removal, plus a margin. Repair: a swap plus a `git worktree add`. Discard runs
# to completion on the daemon either way; this only keeps the edge waiting for its answer.
WORKTREE_CONTROL_RPC_TIMEOUT = DRIVER_SWAP_TIMEOUT_S + DRIVER_RELEASE_WAIT_S + 8 * 60.0 + 120.0

# D-23 sandbox. Facts: a cached read, or a preflight re-run (each subprocess bounded at
# sandbox.PROBE_TIMEOUT_S; four of them) plus the busy check. Toggle: a preflight, a swap
# waited out and a respawn (DRIVER_SWAP_TIMEOUT_S covers claim through verified start),
# plus a margin. The toggle runs to completion on the daemon either way.
SANDBOX_FACTS_RPC_TIMEOUT = 4 * sandbox.PROBE_TIMEOUT_S + 15.0
SANDBOX_TOGGLE_RPC_TIMEOUT = 2 * DRIVER_SWAP_TIMEOUT_S + 4 * sandbox.PROBE_TIMEOUT_S + 30.0

# Remote Control: the CLI registers a claude.ai environment before it answers (bounded
# on the daemon at remote_control.REMOTE_CONTROL_TIMEOUT_S), plus a margin.
REMOTE_CONTROL_RPC_TIMEOUT = remote_control.REMOTE_CONTROL_TIMEOUT_S + 15.0
# A remote sessions call may wait out one claude.ai read (list / first events page) and
# one POST, each bounded by the client's own timeout.
REMOTE_SESSIONS_RPC_TIMEOUT = 60.0

# PR mutations on the owning daemon (D-15): ``merge_pr`` = a 15s live label read + a 60s
# ``gh pr merge``; ``ready_merge`` = that read + two 60s ``gh`` calls. Over the 30s client
# default a slow GitHub made the edge raise ``DaemonTimeout`` before writing the audit
# row while the PR merged anyway. Bound above the daemon's worst case (~135s).
PR_MUTATION_RPC_TIMEOUT = 150.0

# Fork from here (D-8): the daemon makes a fork worktree, then spawns. Sized above the
# worst case of the bounded steps — create_fork_worktree's four tree-sized git calls
# (stash create, ls-files, worktree add, stash apply) at FORK_GIT_TIMEOUT_S each, its
# dozen or so small git calls at GIT_TIMEOUT_S, then the spawn's own budget, plus a
# margin for the bounded untracked copy — so the edge does not give up on a fork the
# daemon will still finish. fork_session is idempotent per request id, so a retry after
# a timeout anyway returns that same child.
FORK_RPC_TIMEOUT = 4 * 600.0 + 12 * 30.0 + SPAWN_RPC_TIMEOUT + 120.0

# Rewind to here (D-9): the daemon may first resume a detached session (a spawn), then
# sends up to three CLI control requests (dry run, rewind_files, rewind_conversation)
# of REWIND_CONTROL_TIMEOUT_S each and reads + writes an undo backup of up to 64 MiB;
# a conversation cut whose reply never came is rolled back with a driver swap
# (DRIVER_SWAP_TIMEOUT_S) plus a backup restore. An undo is one swap plus the restore.
# Sized above the rewind's worst case, with a margin for the backup I/O, so the edge
# does not give up on a rewind the daemon will still finish. Both calls are idempotent
# (rewindId per request id), so a retry after a timeout anyway returns that rewind.
REWIND_RPC_TIMEOUT = (SPAWN_RPC_TIMEOUT + 3 * REWIND_CONTROL_TIMEOUT_S
                      + DRIVER_SWAP_TIMEOUT_S + 120.0)

# Move to host (D-17): export = close the driver + one ``git push`` of the transfer refs
# (git's own network timeout, ~60 s worst case seen) + a GitHub visibility read; import =
# one fetch + ``worktree add`` + a transcript read-to-EOF with retries + a full resume
# (SPAWN_RPC_TIMEOUT); finalize = a recovery snapshot + ``worktree remove``. One budget
# above the worst of them, so the edge never gives up on a step the daemon finishes —
# each step also runs to completion daemon-side, and the lease fences a late finisher.
TRANSFER_RPC_TIMEOUT = SPAWN_RPC_TIMEOUT + 180.0

# Materialization apply (#992): its own budget because it is not spawn-shaped at all.
# The call runs N SEQUENTIAL gh mutations inline in the daemon — one repository read,
# one createIssue per issue (an epic plus every task in the plan), then the batched
# blocked-by chain — so its worst case grows with the decomposition, not with a fixed
# pipeline. Timing out mid-apply is the expensive outcome: the edge would 502 a run
# that is still creating issues, and the journal, not this deadline, is then the only
# way to tell what exists.
MATERIALIZE_RPC_TIMEOUT = 600.0


def _rewind_error(exc: DaemonError) -> Exception:
    """The exception a rewind RPC's error envelope stands for: KeyError for an unknown
    session, RewindError for a known code, else the DaemonError itself (an old
    daemon's UnknownMethod included — the route maps it to ``daemon_outdated``)."""
    if exc.err_type == "KeyError":
        return KeyError(exc.message)
    data = exc.data or {}
    code = data.get("code")
    if exc.err_type == "RewindError" and code in REWIND_CODES:
        reason, failed = data.get("reason"), data.get("failed")
        return RewindError(code, exc.message, reason=reason if isinstance(reason, str) else None,
                           failed=[str(p) for p in failed] if isinstance(failed, list) else None)
    return exc


def _settings_error(exc: DaemonError) -> Exception:
    """The exception a flag-settings RPC's error envelope stands for (D-14): KeyError
    for an unknown session, SettingsError for a known code, else the DaemonError itself
    (an old daemon's UnknownMethod included — the route maps it to ``daemon_outdated``)."""
    if exc.err_type == "KeyError":
        return KeyError(exc.message)
    code = (exc.data or {}).get("code")
    if exc.err_type == "SettingsError" and code in SETTINGS_CODES:
        return SettingsError(code, exc.message)
    return exc


def _remote_sessions_error(exc: DaemonError) -> Exception:
    """The exception a remote sessions RPC's error envelope stands for:
    ``RemoteSessionsError`` for a known code, else the DaemonError itself (an old
    daemon's UnknownMethod included)."""
    from server.remote_sessions import service as rs
    code = (exc.data or {}).get("code")
    if exc.err_type == "RemoteSessionsError" and code in rs.CODES:
        return rs.RemoteSessionsError(code, exc.message)
    return exc


def _remote_control_error(exc: DaemonError) -> Exception:
    """The exception a Remote Control RPC's error envelope stands for: KeyError for an
    unknown session, RemoteControlError for a known code, else the DaemonError itself
    (an old daemon's UnknownMethod included — the route maps it to ``daemon_outdated``)."""
    if exc.err_type == "KeyError":
        return KeyError(exc.message)
    code = (exc.data or {}).get("code")
    if exc.err_type == "RemoteControlError" and code in remote_control.REMOTE_CONTROL_CODES:
        return remote_control.RemoteControlError(code, exc.message)
    return exc


class _WireEvent:
    """Wraps an already-serialized event dict so ws.py's e.to_wire() works.

    ``src_seq`` carries the daemon's per-stream source seq (from the DaemonClient's
    _SeqDict), which ws._forward_live stamps as the additive ``srcSeq`` loss
    telemetry (audit W2.3). ``None`` for a frame with no daemon seq (a GAP sentinel);
    local in-process events aren't _WireEvents at all, so their src_seq reads as None
    and the field is omitted."""
    def __init__(self, wire: dict, src_seq: int | None = None):
        self._wire = wire
        self.src_seq = src_seq

    def to_wire(self) -> dict:
        return self._wire


#: Additive ``create_session`` kwargs an older daemon rejects, by group, with why the
#: group is dropped. See ``RemoteOrchestrator.create_session``.
_CREATE_FALLBACKS: tuple[tuple[tuple[str, ...], str], ...] = (
    # Display routing: the session is virtual there, which it would have been anyway.
    (("client_node", "display"),
     "predates display routing (session will use a virtual display)"),
    # Per-host display target: that daemon has no bridge env; the session stays local.
    (("display_target",),
     "predates the display bridge (session will not open on the target desktop)"),
    # The edge's observed target state: without it the daemon records its own reason.
    (("display_fallback_hint",),
     "predates the bridge fallback hint (the session records its own fallback reason)"),
    # The per-session dispatch toggles: the autopilot pause is re-applied after create;
    # the auto-archive opt-out has no pre-existing setter, so that daemon cannot honour it.
    (("autopilot_paused", "auto_archive_opt_out_reason"),
     "predates per-session toggles (autopilot pause re-applied after create; the "
     "auto-archive opt-out is dropped on this daemon)"),
    # D-16a: no APP_ONLY interception there, so nothing to authorize — the edge refuses
    # app commands bound for it instead (``has_app_command_gate``).
    (("initial_prompt_human",), "predates the app-command gate"),
    # The human-launch marker: that daemon never records it, so the session stays ineligible
    # for Claude in Chrome (deny by default).
    (("launched_by_human",), "predates the human-launch marker (no Claude in Chrome)"),
)


def _create_fallback_for(exc: DaemonError, kwargs: dict) -> tuple[tuple[str, ...], str] | None:
    """The ``_CREATE_FALLBACKS`` group *exc* rejected — a binding TypeError naming one of
    its keys while *kwargs* still carries one — else None (a real error: re-raise)."""
    if exc.err_type != "TypeError":
        return None
    for keys, why in _CREATE_FALLBACKS:
        if (any(f"'{k}'" in exc.message for k in keys)
                and any(k in kwargs for k in keys)):
            return keys, why
    return None


def _is_command_result(wire: Any) -> bool:
    return isinstance(wire, dict) and wire.get("type") == "commandResult"


class RemoteDriverStream:
    """``open_stream()`` shim mirroring the local ``DriverStream`` shape
    (``turn_active`` / ``turn_started_at`` / ``events()`` / ``close()``) so
    ws.py drives both driver flavors through ONE interface — no hasattr
    branching. The flags come from the ensure_driver RPC snapshot; unlike the
    local stream there is no settle race to close on this side: the daemon
    anchors the subscription at ``resume_since`` (just before the open turn's
    user message), so the ring replay IS the snapshot."""

    def __init__(self, driver: "RemoteDriver") -> None:
        self._driver = driver
        self.turn_active = driver.turn_active
        self.turn_started_at = driver.turn_started_at

    def events(self):
        return self._driver.events()

    def close(self) -> None:
        # Leak guard for the WS attach error path, like DriverStream.close(). The
        # join_live() queue is registered before events() is iterated, and a
        # never-started async generator skips its finally — so release it here.
        self._driver.release_live()


class RemoteDriver:
    """Driver-shaped shim so ws.py can consume a remote session like a local one.

    ws.py needs ``.open_stream()`` (returning a stream with ``turn_active`` /
    ``turn_started_at`` / ``events()`` / ``close()``), ``.current_status()``
    (sync, returns str), and ``.queued()`` (sync, returns list).
    """
    def __init__(self, client, session_id: str, status="idle", queued=None, head_seq=None,
                 resume_since=None, turn_active=False,
                 turn_started_at: float | None = None, permission_mode: str | None = None):
        self._client = client
        self._session_id = session_id
        self._status = status
        self.mode = permission_mode
        self._queued = queued or []
        self._head_seq = head_seq
        # Where to resume the daemon topic: while a turn is open this is just before its
        # user message, so the whole in-progress turn replays from the ring; else from-now.
        self._resume_since = resume_since if resume_since is not None else head_seq
        self.turn_active = bool(turn_active)
        # Epoch seconds of the open turn's start (None when idle), from the daemon's
        # ensure_driver snapshot. ws.py hands it to replay_window so the incomplete-
        # turn drop only trims the turn that actually IS in progress — mirrors the
        # local ClaudeAgentDriver.turn_started_at property.
        self.turn_started_at = turn_started_at
        self._bg_tasks: set[asyncio.Task] = set()
        # Wave-3 cursor catch-up (audit W2.3), FINDING-1 atomic commitment. When
        # ``_catch_up_snapshot`` is pinned (via join_live + pin_catch_up, driven by ws.py
        # BEFORE resumeOk is enqueued), events() replays that already-fetched ring_tail
        # snapshot then continues on the shared live fan-out joined at ``_live``, deduped by
        # seq (src <= head). The snapshot is fetched and pinned while the fan-out is already
        # joined, so a not-covered result takes the full-replay path and resumeOk is only
        # ever sent with the snapshot in hand — no silent-gap window between probe and fetch.
        # ``_live`` is the fan-out iterator joined synchronously by join_live(); events()
        # reuses it on BOTH paths (catch-up replay, or a not-covered full-replay forward).
        # None everywhere ⇒ ordinary non-catch-up attach: events() subscribes for itself.
        self._live = None
        self._release_live = None
        self._catch_up_snapshot: list[dict] | None = None
        self._catch_up_head: int | None = None

    def current_status(self) -> str:
        return self._status

    def queued(self) -> list:
        return self._queued

    def queue_wire(self) -> list[dict]:
        """Structured queue snapshot, mirroring local ClaudeAgentDriver.queue_wire so
        ws.py can re-emit queued-prompt chips on reattach in remote mode too.

        Without this, ws.py's `driver.queue_wire()` raised AttributeError on every
        remote attach (caught, but it meant queued prompts were invisible — a prompt
        typed while a turn was busy vanished with no feedback). The remote
        ensure_driver snapshot carries queued prompt *text* only (driver.queued()),
        not image refs, so images are omitted here; the live QueueUpdate events that
        stream over .events() carry the full wire shape with images."""
        return [{"text": t, "images": []} for t in self._queued]

    def seed_idle_suggestions(self, user_text: str, assistant_text: str) -> None:
        """Seed idle-session suggestions on the daemon-side driver (best-effort).

        Mirrors the local Driver.seed_idle_suggestions sync, fire-and-forget shape
        so the WS attach path (suggestions.kick_idle_suggestions) drives a remote
        session identically to a local one — without this, daemon mode raises
        AttributeError and idle sessions never get seeded suggestions. Schedules
        the RPC and returns immediately; any failure is logged, never raised.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no event loop to schedule on — skip (best-effort)
        task = loop.create_task(self._client.call(
            "seed_idle_suggestions",
            session_id=self._session_id,
            user_text=user_text,
            assistant_text=assistant_text,
        ))
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled() and t.exception() is not None:
                log.warning("RemoteDriver.seed_idle_suggestions RPC failed for %s: %s",
                            self._session_id, t.exception())

        task.add_done_callback(_done)

    def join_live(self) -> None:
        """Join the shared live fan-out synchronously (FINDING-1 atomic commitment step 1).

        From this instant every newly-published event is captured in our subscriber queue,
        so anything the ring_tail snapshot fetched NEXT does not cover (seq > its head) is
        guaranteed to already be queued here. ws.py calls this BEFORE fetching the snapshot,
        which is BEFORE resumeOk — the ordering that makes the catch-up gapless. Idempotent:
        a second call is a no-op. Per-attach and safe: ensure_driver mints a fresh
        RemoteDriver every attach, so a joined fan-out never leaks across attaches."""
        if self._live is None:
            self._live, self._release_live = self._client.subscribe_with_release(
                self._session_id, since=self._resume_since)

    def release_live(self) -> None:
        """Deregister the join_live() subscriber queue. Idempotent; a no-op when never
        joined. Safe after events() ran too (the generator's finally already did it)."""
        release, self._release_live = self._release_live, None
        if release is not None:
            release()

    def pin_catch_up(self, snapshot: list[dict], head: int) -> None:
        """Pin the ring_tail snapshot (FINDING-1 atomic commitment step 2).

        ws.py fetches the one-shot ring_tail snapshot AFTER join_live and, only if it comes
        back covered, pins it here and THEN enqueues resumeOk — so resumeOk is never sent
        without the snapshot already in hand (closes the silent-gap window between the
        ring_covers probe and the snapshot fetch). events() replays this snapshot then
        continues on the already-joined fan-out, deduping the overlap by daemon seq
        (src <= head).

        Raises RuntimeError when join_live() has not run first: a snapshot fetched
        without a joined fan-out has a silent-gap window (events between its head and
        the eventual join are captured by NOBODY), and joining late here cannot close
        it. Both callers (ws._maybe_catch_up, prepare_open_turn_resupply) satisfy the
        order today; this makes the invariant fail-fast under refactor instead of
        comment-enforced. The raise fires BEFORE the caller enqueues resumeOk, so an
        ordering regression fails the attach loudly (→ full replay on retry) rather
        than committing a catch-up the client would render with a hole in it."""
        if self._live is None:
            raise RuntimeError(
                "pin_catch_up before join_live (FINDING-1 ordering violated): "
                "refusing to commit a catch-up snapshot that may have a silent gap")
        self._catch_up_snapshot = snapshot
        self._catch_up_head = head

    async def prepare_open_turn_resupply(self) -> bool:
        """Pin a one-shot ring snapshot of the OPEN turn so events() re-supplies it to
        this attach. Returns False when the ring no longer covers the turn anchor (or
        the fetch failed) — the caller must then KEEP the turn in the disk replay.

        Why this exists (incident 2026-07-07, session fced5538): the shared DaemonClient
        keeps ONE daemon-side subscription per stream — only the FIRST local subscriber
        triggers the daemon's replay-on-subscribe, and nothing ever unsubscribes. So a
        RE-attach's ``subscribe(since=resume_since)`` is silently ignored: the new queue
        joins the fan-out at "now" and the open turn the disk replay just dropped
        (``drop_incomplete_turn``) is re-supplied by NOBODY — the view resets to only
        post-attach events until the turn settles to disk. Exactly the trap the
        ``ring_tail`` docstring (server/ipc/daemon.py) warns about for the catch-up
        path; this applies its snapshot-then-dedup answer to the ordinary live attach.

        Same FINDING-1 atomic ordering as the wave-3 catch-up: join the fan-out FIRST
        (everything published after the snapshot head is then already queued), fetch
        ``ring_tail`` at the turn anchor, and pin only a covered snapshot. Coverage is
        re-verified AT FETCH TIME by the daemon, so an eviction between the
        ensure_driver snapshot and this call degrades safely to False."""
        self.join_live()
        try:
            snap = await self._client.call(
                "ring_tail", session_id=self._session_id, since=self._resume_since)
        except Exception:
            log.warning("RemoteDriver.prepare_open_turn_resupply: ring_tail failed for %s",
                        self._session_id, exc_info=True)
            return False
        if not snap.get("covered"):
            return False
        self.pin_catch_up(snap["events"], snap["head"])
        return True

    def open_stream(self) -> RemoteDriverStream:
        """Uniform attach interface with the local ClaudeAgentDriver.open_stream()."""
        return RemoteDriverStream(self)

    async def events(self):
        # Reuse the fan-out already joined at commit time (join_live) when a catch-up was
        # prepared — that SAME subscription captured everything published after the snapshot
        # head, so nothing is lost. A not-covered catch-up also left a joined fan-out (used
        # here for the full-replay live forward). An ordinary attach never joined, so join
        # now, anchored at resume_since.
        live = self._live if self._live is not None else self._client.subscribe(
            self._session_id, since=self._resume_since)
        if self._catch_up_snapshot is None:
            async for wire in live:
                # The DaemonClient delivers a _SeqDict carrying the daemon source seq on
                # .src_seq; a plain dict (or GAP sentinel) reads as None. Surface it so
                # ws._forward_live can stamp srcSeq telemetry.
                src = getattr(wire, "src_seq", None)
                if self._replayed_command_result(wire, src):
                    continue
                yield _WireEvent(wire, src)
            return

        # Cursor catch-up: replay the pinned ring_tail snapshot (fetched by ws.py while the
        # fan-out was already joined and BEFORE resumeOk), then continue live. Because the
        # snapshot supplies cursor+1..head and the fan-out captured everything > head, the
        # join has no gap.
        head = self._catch_up_head
        for item in self._catch_up_snapshot:
            if _is_command_result(item["event"]):
                continue      # replayed: see _replayed_command_result
            yield _WireEvent(item["event"], item["seq"])
        # Continue live, dropping the overlap already delivered by the snapshot (seq<=head).
        # A GAP sentinel (src_seq None) is never an overlap — always forward it.
        async for wire in live:
            src = getattr(wire, "src_seq", None)
            if src is not None and src <= head:
                continue
            if self._replayed_command_result(wire, src):
                continue
            yield _WireEvent(wire, src)

    def _replayed_command_result(self, wire: Any, src: int | None) -> bool:
        """A ``commandResult`` the daemon ring REPLAYED to this attach — published at or
        before the attach's head (``head_seq``). It is a one-shot notice for whoever was
        attached when the command ran (D-16a: ``/plan``, ``/fast`` … typed as a prompt),
        not turn content, so a re-attach must not show it again. The in-process driver
        keeps it out of its replay buffer (``claude_driver._TURN_CONTENT``); this is the
        same rule for the daemon ring, which holds every event."""
        return (_is_command_result(wire) and src is not None
                and self._head_seq is not None and src <= self._head_seq)


class AppCommandGateUnavailable(RuntimeError):
    """A create-time initial prompt is an app command (``/plan``, ``/fast``…) bound for a
    host whose daemon predates the ``APP_ONLY`` gate (D-16a): it would reach the CLI as
    plain text, so the launch is refused instead. ``str(exc)`` is the user-facing text."""


class RemoteOrchestrator:
    #: How long a daemon's `/info` answer (engines, capabilities) is reused before
    #: re-asking. Short enough that a runner losing its Codex binary — or an upgrade
    #: gaining a capability — is noticed within one probe cycle, long enough that a
    #: burst of Codex launches or app commands is one round trip.
    _INFO_TTL_S = 20.0

    def __init__(self, client):
        self._client = client
        self._global_subs: set[asyncio.Queue] = set()
        self._global_pump: asyncio.Task | None = None
        self._info_cache: tuple[float, dict, str | None] | None = None
        # The three GitHub seams the edge-local map-changes service takes — the
        # same names ``SessionOrchestrator`` uses, so a test swaps them the same
        # way in either mode (they are ``GhWrite.__init__`` default arguments,
        # which patching after import cannot reach).
        import os

        from viberpit import gitrepos
        self._gh_run = gitrepos._run_gh
        self._gh_token_provider = gitrepos.app_token_for_repo
        self._gh_env = os.environ

    async def _daemon_info(self) -> dict | None:
        """This daemon's `/info`, cached for ``_INFO_TTL_S``; None when it cannot answer.
        Never raises: unreachable is a *health* failure that each caller's own error
        handling already covers, and each caller picks its own safe reading of None."""
        now = time.monotonic()
        cached = self._info_cache
        # Keyed on the daemon epoch too: a host rolled back new → old restarts, so a
        # changed epoch means the cached capabilities describe a process that is gone.
        if (cached is not None and now - cached[0] < self._INFO_TTL_S
                and cached[2] == self._client.epoch):
            return cached[1]
        try:
            info = await self._client.info()
        except Exception:  # noqa: BLE001 -- an unreachable daemon offers nothing new
            # INFO, not WARNING: WARNING auto-files an issue, and this fires on every
            # app command / engine probe for as long as the daemon is down.
            log.info("remote: /info unavailable — engines read as legacy, app commands "
                     "refused until it answers", exc_info=True)
            return None
        if not isinstance(info, dict):
            return None
        self._info_cache = (now, info, self._client.epoch)
        return info

    async def _engines(self) -> dict:
        """This daemon's advertised engines. Never raises.

        A daemon that cannot answer `/info` at all is reported as the legacy
        Claude-only map: inventing "Codex is fine" here would turn it into a launch
        that fails much later and much less legibly.
        """
        from server.sessions.host_engines import LEGACY_ENGINES, parse_engines_info

        info = await self._daemon_info()
        if info is None:
            return dict(LEGACY_ENGINES)
        return parse_engines_info(info)

    async def has_app_command_gate(self, session_id: str) -> bool:
        """Does this daemon's ``send_prompt`` intercept ``APP_ONLY`` commands (D-16a)?
        False for a daemon that predates it — it would hand ``/fast on`` or
        ``/output-style X`` to the CLI — and for one whose `/info` cannot be read (fail
        closed: the edge then refuses the command itself). *session_id* is only the
        fleet routing key; the answer is per daemon."""
        from server.ipc.protocol import CAP_APP_COMMAND_GATE, CAPABILITIES_INFO_KEY

        info = await self._daemon_info()
        caps = (info or {}).get(CAPABILITIES_INFO_KEY)
        return isinstance(caps, list) and CAP_APP_COMMAND_GATE in caps

    async def _require_engine(self, engine: AgentEngine) -> None:
        """Raise ``AgentEngineUnavailable`` unless this daemon can run *engine*."""
        from server.sessions.host_engines import (
            engine_dispatchable,
            expected_contract_sha256,
        )

        ok, reason = engine_dispatchable(
            await self._engines(), engine,
            expected_contract_sha256=expected_contract_sha256(engine))
        if not ok:
            log.info("remote: refusing %s launch — %s", engine.value, reason)
            raise AgentEngineUnavailable(engine)

    async def list_sessions(self, *, include_assistant: bool = False) -> list[SessionRecord]:
        # Sent only when True so the wire shape is unchanged for every existing caller
        # (an older daemon simply ignores an unknown param, but not sending it at all
        # keeps the default path byte-identical).
        kw = {"include_assistant": True} if include_assistant else {}
        r = await self._client.call("list_sessions", **kw)
        return [SessionRecord.from_dict(d) for d in r["sessions"]]

    async def pr_for(self, repo, branch) -> "PullRequestInfo | None":
        """Resolve a session's PR via the daemon's poller cache (None if absent)."""
        if not repo or not branch:
            return None
        r = await self._client.call("pr_for", repo=repo, branch=branch)
        info = r.get("pr")
        return PullRequestInfo.from_dict(info) if info else None

    @rpc_deadline
    async def prs_for(self, session_id: str, *, timeout: float | None = None) -> "list[PullRequestInfo]":
        """Resolve a session's full PR list via the daemon (empty if none).

        ``timeout`` is the caller's deadline pushed INTO the RPC (see
        server.sessions.facade.call_with_deadline) — never race this from outside."""
        r = await self._client.call("prs_for", session_id=session_id, timeout=timeout)
        return [PullRequestInfo.from_dict(d) for d in (r.get("prs") or [])]

    @rpc_deadline
    async def prs_for_many(self, session_ids: list[str], *,
                           timeout: float | None = None) -> "dict[str, list[PullRequestInfo]]":
        """Batched :meth:`prs_for`. One RPC for the whole page instead of one per session.

        ``timeout`` is the caller's deadline pushed INTO the RPC — never race this from
        outside (see server.sessions.facade.call_with_deadline)."""
        r = await self._client.call("prs_for_many", session_ids=list(session_ids),
                                    timeout=timeout)
        by_sid = (r or {}).get("prs") if isinstance(r, dict) else None
        return {sid: [PullRequestInfo.from_dict(d) for d in (v or [])]
                for sid, v in (by_sid or {}).items()}

    async def all_prs(self) -> "list[PipelinePr]":
        """Resolve the full PR population (joined to sessions) via the daemon."""
        from server.github.pr_status import PipelinePr
        r = await self._client.call("all_prs")
        return [PipelinePr.from_dict(d) for d in (r.get("prs") or [])]

    async def pr_detail(self, repo: str, number: int) -> "dict | None":
        """Resolve one PR's detail (checks, reviews, mergeability, session) via
        the daemon (already JSON-safe)."""
        r = await self._client.call("pr_detail", repo=repo, number=number)
        return (r or {}).get("detail")

    async def all_repos_stage_models(self) -> "dict":
        """Resolve per-repo StageModels from the daemon."""
        from server.pipeline.track import StageModel
        r = await self._client.call("all_repos_stage_models")
        return {k: StageModel.from_dict(v) for k, v in (r.get("models") or {}).items()}

    async def all_merge_trains(self) -> "dict":
        """Resolve per-repo MergeTrainState (the merge-train widget) from the daemon."""
        from server.pipeline.merge_train import MergeTrainState
        r = await self._client.call("all_merge_trains")
        return {k: MergeTrainState.from_dict(v) for k, v in (r.get("trains") or {}).items()}

    async def latest_queue_entries(self) -> "dict":
        """Resolve the newest merge-queue observation per repo from the daemon.

        QueueEntry is a flat frozen dataclass with no to_dict/from_dict, so the RPC
        wires each entry as a plain field dict (dataclasses.asdict) and we rebuild it.
        """
        from server.github.merge_queue import QueueEntry
        r = await self._client.call("latest_queue_entries")
        return {
            repo: [QueueEntry(**e) for e in entries]
            for repo, entries in (r.get("queues") or {}).items()
        }

    async def main_tip_lane_health(self) -> "dict[str, dict]":
        """Resolve each watched repo's default-branch ``laneHealth`` (#3733) from the
        daemon (already JSON-safe)."""
        r = await self._client.call("main_tip_lane_health")
        return dict((r or {}).get("health") or {})

    async def check_insights(self, repo: str, window: str) -> dict:
        """Resolve per-repo Check Health insights from the daemon (already JSON-safe)."""
        return await self._client.call("check_insights", repo=repo, window=window)

    async def ready_merge(self, repo: str, number: int) -> dict:
        """Arm ready + auto-merge on a PR via the daemon (already JSON-safe)."""
        return await self._client.call(
            "ready_merge", timeout=PR_MUTATION_RPC_TIMEOUT, repo=repo, number=number)

    async def merge_pr(self, repo: str, number: int) -> dict:
        """Squash-merge a PR now via the daemon (already JSON-safe; D-15)."""
        return await self._client.call(
            "merge_pr", timeout=PR_MUTATION_RPC_TIMEOUT, repo=repo, number=number)

    async def disable_auto_merge(self, repo: str, number: int) -> dict:
        """Disable a PR's auto-merge via the daemon (already JSON-safe; D-15)."""
        return await self._client.call(
            "disable_auto_merge", timeout=PR_MUTATION_RPC_TIMEOUT, repo=repo, number=number)

    async def deploy_config_list(self) -> dict:
        """List all deploy-env configs via the daemon."""
        r = await self._client.call("deploy_config_list")
        return r.get("configs") or {}

    async def deploy_config_put(
        self, repo: str, environments: list[dict], enabled: bool = True
    ) -> None:
        """Upsert one repo's deploy-env config via the daemon."""
        await self._client.call(
            "deploy_config_put", repo=repo, environments=environments, enabled=enabled
        )

    async def deploy_status(self) -> dict:
        """Watcher's per-repo env health cache via the daemon."""
        r = await self._client.call("deploy_status")
        return r.get("status") or {}

    async def git_credential_alerts(self) -> dict:
        """Stale git-credential alerts (#670) via the daemon — the process that
        runs ``ensure_clone`` and owns the registry."""
        return await self._client.call("git_credential_alerts")

    async def dismiss_git_credential_alert(self, repo: str) -> dict:
        """Clear one repo's stale-credential alert (#670) via the daemon."""
        return await self._client.call("dismiss_git_credential_alert", repo=repo)

    async def list_adoptable_candidates(self) -> list[dict]:
        """Adoption candidates via the daemon — /proc discovery runs on the daemon
        host, not this edge process (#709 finding 4)."""
        r = await self._client.call("list_adoptable_candidates")
        return r if isinstance(r, list) else []

    async def migrate_archive_home(
        self, old_home: str | None, new_home: str | None, archived_ids: list[str],
    ) -> dict:
        """Move archived session dirs on the daemon's filesystem (#709 finding 5)."""
        return await self._client.call(
            "migrate_archive_home", old_home=old_home, new_home=new_home,
            archived_ids=archived_ids,
        )

    async def cloned_repos(self, names: list[str]) -> list[str]:
        """Which repos have a clone present on the daemon host (#709 finding 6)."""
        r = await self._client.call("cloned_repos", names=names)
        return r if isinstance(r, list) else []

    async def request_pr_fix(self, session_id: str, pr_number: int) -> str:
        """Inject the branch-aware fix prompt for PR #pr_number via the daemon.

        Proxies the local orchestrator's request_pr_fix so the manual 'Fix PR #N'
        endpoint works in daemon mode. Returns the status string ("sent" /
        "no_session" / "no_pr" / "not_actionable").
        """
        return await self._client.call("request_pr_fix", session_id=session_id, pr_number=pr_number)

    async def automation_overview(self) -> dict:
        """Batched observed status and bounded actionable counts via the daemon."""
        result = await self._client.call("automation_overview")
        return result if isinstance(result, dict) else {}

    async def capacity_readout(self) -> dict:
        """The capacity governor's ceiling stack (spec 2026-09-19 §5), via the daemon."""
        result = await self._client.call("capacity_readout")
        return result if isinstance(result, dict) else {}

    async def automation_statuses(self) -> "dict[str, dict]":
        """Rendered live status per automation id (badge text/level), via the daemon."""
        return await self._client.call("automation_statuses")

    async def resume_recovery_status(self) -> "dict":
        """Live deploy-resume failure set ({failed, gaveUp}) for the banner, via the
        daemon — the single source of truth for which sessions are still not live."""
        return await self._client.call("resume_recovery_status")

    async def startup_report(self) -> "dict":
        """The daemon's boot outcomes (rehydrate/rearm counts + step errors) for
        /api/daemon/health — a failed rehydrate must be observable from the edge."""
        r = await self._client.call("startup_report")
        return r if isinstance(r, dict) else {}

    async def automation_actionable(self, automation_id: str) -> "list[dict]":
        """Actionable items for *automation_id*, via the daemon."""
        r = await self._client.call("automation_actionable", automation_id=automation_id)
        return r.get("items") or []

    async def automation_trigger(self, automation_id: str, item_id: str, kind: str,
                                 identity: str | None = None) -> dict:
        """Trigger a manual action for an item on *automation_id*, via the daemon."""
        return await self._client.call("automation_trigger", automation_id=automation_id,
                                       item_id=item_id, kind=kind, identity=identity,
                                       timeout=SPAWN_RPC_TIMEOUT)

    async def automation_inbox(self, automation_id: str, op: str, params: dict | None = None,
                               identity: str | None = None) -> dict:
        """One clustered-inbox op (#2936), via the daemon. Filing or commenting runs
        gh inline (seconds, more on a slow API), so it gets the long budget: an edge
        timeout on a create the daemon completes invites a retry that files twice."""
        return await self._client.call("automation_inbox", automation_id=automation_id, op=op,
                                       params=params or {}, identity=identity,
                                       timeout=SPAWN_RPC_TIMEOUT)

    async def pr_doctor_job(self, job_id: str) -> dict | None:
        """Current state of an async pr-doctor trigger job, via the daemon (issue
        #668). A quick read — the default RPC timeout is fine (unlike the trigger,
        which needed SPAWN_RPC_TIMEOUT while it blocked on clone+spawn)."""
        return await self._client.call("pr_doctor_job", job_id=job_id)

    async def consolidation_candidates(self, repo: str | None = None) -> dict:
        """Open PRs + suggested consolidation clusters, via the daemon."""
        return await self._client.call("consolidation_candidates", repo=repo)

    async def automation_consolidate(self, repo: str, numbers: list[int]) -> dict:
        """Spawn a consolidation session for the selected PRs, via the daemon."""
        return await self._client.call("automation_consolidate", repo=repo, numbers=numbers,
                                       timeout=SPAWN_RPC_TIMEOUT)

    async def backlog_candidates(self) -> "list[dict]":
        """Current eligible issue candidates for manual dispatch, via the daemon."""
        r = await self._client.call("backlog_candidates")
        return r if isinstance(r, list) else []

    async def backlog_runner_dispatch(self, refs: "list[str]", model: "str | None" = None) -> dict:
        """Manually claim + spawn a batch for *refs*, via the daemon. *model* (the
        approve-escalation pin) rides along only when set, so a daemon from before
        the parameter still accepts the unpinned call during a rolling upgrade."""
        params: dict = {"refs": refs}
        if model is not None:
            params["model"] = model
        return await self._client.call("backlog_runner_dispatch", timeout=SPAWN_RPC_TIMEOUT,
                                       **params)

    async def get_session(self, session_id: str) -> SessionRecord | None:
        r = await self._client.call("get_session", session_id=session_id)
        return SessionRecord.from_dict(r["session"]) if r["session"] is not None else None

    async def find_assistant(self, owner_identity: str) -> SessionRecord | None:
        """The live assistant thread owned by *owner_identity*, or None.

        `None` is a load-bearing answer, not an empty result: POST /api/assistant/session
        branches on it to choose resume-vs-create, so it must survive the RPC as None
        rather than as a falsy record (mirrors get_session)."""
        r = await self._client.call("find_assistant", owner_identity=owner_identity)
        return SessionRecord.from_dict(r["session"]) if r["session"] is not None else None

    async def _call_create_session(self, kwargs: dict) -> dict:
        """RPC ``create_session`` call plus the in-process error reconstruction.

        Isolated so the SAME reconstruction runs whether *kwargs* is the
        original request or the stripped rolling-upgrade retry — a DaemonError
        surfacing from the retry (e.g. a genuine AllAccountsBusy from the old
        daemon) must not skip this and propagate raw. The reconstruction itself
        (``reconstruct_create_session_error``) is faithful to the in-process error
        contract across the RPC boundary — the edge's create handler renders a
        clear "all accounts at limit, resets <date>" message only if it catches
        AllAccountsBusy by type, not a generic DaemonError → opaque 500.
        """
        try:
            # The spawn budget, not the 30s default: this RPC blocks on worktree
            # create + claude start (see SPAWN_RPC_TIMEOUT for the duplicate it made).
            return await self._client.call("create_session", timeout=SPAWN_RPC_TIMEOUT,
                                           **kwargs)
        except DaemonError as exc:
            # Shared with the primary daemon's own loopback call into its co-located
            # edge (server/sessions/internal_dispatch.py) — one place decides which
            # err_types get reconstructed into their real exception type.
            reconstructed = reconstruct_create_session_error(exc)
            if reconstructed is exc:
                raise
            raise reconstructed from exc

    async def create_session(self, **kwargs) -> SessionRecord:
        # Host selection has already happened, so this is the one point that knows the
        # daemon: an app command in the initial prompt (a multi-line one included, which
        # the edge's single-line guard misses) must not reach a daemon without the gate.
        app_cmd = app_only_command(kwargs.get("initial_prompt"))
        if app_cmd is not None and not await self.has_app_command_gate(""):
            refusal = app_command_refusal(app_cmd.name, human=True, daemon_gate=False)
            if refusal:
                raise AppCommandGateUnavailable(refusal["data"]["text"])
        if "engine" in kwargs:
            engine = parse_agent_engine(kwargs["engine"])
            if engine is AgentEngine.CLAUDE_CODE:
                # Old protocol-v1 daemons do not accept this additive key. Claude is
                # the legacy default, so omission preserves rolling compatibility.
                kwargs.pop("engine")
            else:
                # Ask the daemon itself, not the registry. The fleet probe's snapshot
                # is what RANKED this host; it can be up to a probe interval old, and
                # a daemon that restarted without its Codex binary in between would
                # otherwise be handed a launch it cannot start. Claude never pays for
                # this — the branch above returns before the round trip.
                await self._require_engine(engine)
        # Rolling upgrade: a daemon older than an additive kwarg rejects it at call
        # binding, before any work — one TypeError per call, naming one key. So strip the
        # named key's group and retry until the call binds: a daemon several releases
        # behind sheds each group in turn. Every retry goes back through
        # _call_create_session, so a genuine error from it (AllAccountsBusy/CloneError/
        # GhError) still reconstructs instead of propagating as a raw DaemonError. INFO:
        # an old daemon during an upgrade window is expected, not an incident.
        attempt = dict(kwargs)
        while True:
            try:
                r = await self._call_create_session(attempt)
                break
            except DaemonError as exc:
                fallback = _create_fallback_for(exc, attempt)
                if fallback is None:
                    raise
                keys, why = fallback
                log.info("daemon %s; creating without %s", why, "/".join(keys))
                attempt = {k: v for k, v in attempt.items() if k not in keys}
        if kwargs.get("autopilot_paused") and "autopilot_paused" not in attempt:
            # The autopilot half of the toggles goes through set_autopilot_paused, an
            # RPC every daemon already serves.
            await self.set_autopilot_paused(r["session"]["id"], True)
        return SessionRecord.from_dict(r["session"])

    async def send_prompt(self, session_id: str, text: str, images=None, *,
                          interrupt: bool = False,
                          context: PromptContext | None = None,
                          command_origin: str | None = None,
                          identity: str | None = None) -> str | None:
        # This is the hop the deployed edge actually takes (app.state.sessions is a
        # RemoteOrchestrator, or a FleetOrchestrator whose _make_per_session splats
        # **kwargs into one), so every optional send_prompt kwarg has to exist here or
        # it raises TypeError in production while every in-process test passes.
        # `context` is only forwarded when set: a newer edge talking to an older
        # daemon then sends the exact pre-chip payload.
        extra: dict = {"context": context} if context is not None else {}
        # The APP_ONLY gate's sender (D-16a S1), only when set: the daemon refuses an
        # app command from any call that does not name a human origin.
        if command_origin is not None:
            extra["command_origin"] = command_origin
        if identity is not None:
            extra["identity"] = identity
        r = await self._client.call("send_prompt", session_id=session_id, text=text,
                                    images=images, interrupt=interrupt, **extra)
        return (r or {}).get("status")

    def daemon_sha(self) -> str | None:
        """The daemon's running git sha, or None before first /info contact.

        Sync cached-field read (no RPC), mirroring daemon_epoch. /healthz reports it
        so the deploy gate can reject an edge/daemon version skew."""
        return self._client.sha

    def daemon_pool_stats(self) -> dict | None:
        """The RPC connection pool's occupancy, or None if the client cannot report it.

        Sync cached-field read (no RPC), mirroring daemon_sha/daemon_epoch — deliberately,
        because the condition it reports is precisely the one in which an RPC cannot
        complete. ``/api/daemon/health`` renders it so a wedged pool is visible in the
        journal and the dashboard instead of needing `ss -tn state close-wait` on the box
        (issue #734)."""
        stats = getattr(self._client, "pool_stats", None)
        return stats() if stats is not None else None

    def daemon_epoch(self) -> str | None:
        """The daemon's current process epoch, or ``None`` if the edge hasn't reached
        ``/info`` yet. Sync (a cached-field read via DaemonClient.epoch — no RPC). ws.py's
        cursor catch-up reads it to reject a stale cross-epoch ``sinceEpoch`` after a daemon
        restart (#497). The epoch gate is deliberately an EDGE concern: the edge already
        tracks the daemon epoch cheaply here, so it is NOT threaded through the
        ring_covers/ring_tail RPCs."""
        return self._client.epoch

    async def ring_covers(self, session_id: str, since: int | None) -> tuple[bool, str | None]:
        """Ask the daemon whether its replay ring can resume ``session_id`` from ``since``
        (the browser's contiguous srcSeq cursor) with no GAP — the wave-3 cursor-catchup
        coverage probe (audit W2.3). The edge decides resumeOk vs full replay off this
        BEFORE enqueuing anything, so a not-covered cursor never half-sends resumeOk. A
        daemon/RPC error surfaces to the caller, which treats it as not-covered.

        Returns ``(covered, epoch)``: the daemon's CURRENT process epoch rides the same
        response so the edge's epoch gate is authoritative at gate time (#497 stale-epoch RPC
        race). The cached ``daemon_epoch()`` can lag a restart (events-reader in backoff);
        this epoch is what the daemon reports RIGHT NOW over the RPC ``_http`` channel, so a
        cursor minted under the old epoch is rejected even before the reader has reconnected.
        ``epoch`` is None only against an old daemon that predates the field."""
        r = await self._client.call("ring_covers", session_id=session_id, since=since)
        return bool(r.get("covered")), r.get("epoch")

    async def ring_tail(self, session_id: str, since: int | None) -> dict:
        """One-shot ring snapshot after ``since`` (the wave-3 catch-up tail): the commit-time
        coverage re-check. ws.py's attach handler fetches this AFTER driver.join_live() and
        BEFORE resumeOk — a covered result pins the snapshot (driver.pin_catch_up) and lets
        resumeOk go out; a not-covered result (ring evicted between the ring_covers probe and
        here) falls back to the full disk replay with no resumeOk (FINDING-1 atomicity).
        Returns ``{covered, events:[{seq,event}], head}``; the driver replays ``events`` then
        continues live, deduping the overlap by ``head`` (see daemon.ring_tail)."""
        return await self._client.call("ring_tail", session_id=session_id, since=since)

    @rpc_deadline
    async def ensure_driver(self, session_id: str, identity: str = SYSTEM_IDENTITY,
                            *, timeout: float | None = None) -> "RemoteDriver | None":
        """Resume (or fetch) a session's driver in the daemon.

        ``timeout`` is the caller's deadline pushed INTO the RPC; expiry raises
        DaemonTimeout, which ws.py maps to SESSION_RESUME_TIMEOUT."""
        r = await self._client.call("ensure_driver", session_id=session_id, identity=identity,
                                    timeout=timeout)
        if not r["found"]:
            return None
        return RemoteDriver(self._client, session_id, status=r["status"], queued=r["queued"],
                            head_seq=r.get("head_seq"), resume_since=r.get("resume_since"),
                            turn_active=r.get("turn_active", False),
                            turn_started_at=r.get("turn_started_at"),
                            permission_mode=r.get("permission_mode"))

    async def archive_session(self, session_id, *, archived_by: str = "user",
                              context: dict | None = None):
        # Mirrors SessionOrchestrator.archive_session's keyword-only audit pair. Both are
        # forwarded only when they differ from that signature's defaults, so the dashboard's
        # plain archive keeps its exact pre-existing wire shape and a rolling deploy where
        # the daemon is older than the edge cannot TypeError on an unexpected **params key.
        extra: dict[str, object] = {}
        if archived_by != "user":
            extra["archived_by"] = archived_by
        if context is not None:
            extra["context"] = context
        return await self._client.call("archive_session", session_id=session_id, **extra)

    async def resume_interrupted(self, session_id: str, identity: str = SYSTEM_IDENTITY) -> str:
        """Proxy the owning daemon's resume_interrupted (re-attach + nudge a
        restart-interrupted session). Returns "resumed" / "skipped:<reason>" / "no_driver"."""
        return await self._client.call(
            "resume_interrupted", timeout=SPAWN_RPC_TIMEOUT,
            session_id=session_id, identity=identity)

    async def reload_session(self, session_id: str, identity: str = SYSTEM_IDENTITY) -> str:
        """Proxy the owning daemon's reload_session (rebuild the driver in place).
        Returns "reloaded" / "reloading" / "skipped:<reason>" / "no_driver"."""
        return await self._client.call(
            "reload_session", timeout=SPAWN_RPC_TIMEOUT,
            session_id=session_id, identity=identity)

    async def rotate_to_best(self, session_id: str, identity: str = SYSTEM_IDENTITY) -> str:
        """Proxy the owning daemon's rotate_to_best (move to the next best account).
        Returns "rotated" / "skipped:<reason>" / "no_driver"."""
        return await self._client.call(
            "rotate_to_best", timeout=SPAWN_RPC_TIMEOUT,
            session_id=session_id, identity=identity)

    async def set_account_pin(self, session_id: str, pinned: bool) -> str:
        """Proxy the owning daemon's set_account_pin. Returns "pinned" / "unpinned" /
        "skipped:not-found"."""
        return await self._client.call(
            "set_account_pin", session_id=session_id, pinned=pinned)

    async def permanent_delete(self, session_id):
        return await self._client.call("permanent_delete", session_id=session_id)

    async def delete_state(self, session_id):
        """"pending" | "stuck" | None for a permanent delete that kept its row (FR-404),
        from the daemon that owns the directory it could not remove. A daemon that
        predates the RPC tracks no kept rows, so None (→ the 404 the API always gave)."""
        try:
            return await self._client.call("delete_state", session_id=session_id)
        except DaemonError as exc:
            if exc.err_type != "UnknownMethod":
                raise
            return None

    async def pending_delete_states(self) -> dict[str, str]:
        """session id → "pending" | "stuck" for every kept row on that daemon (FR-404);
        ``{}`` from a daemon that predates the RPC."""
        try:
            r = await self._client.call("pending_delete_states")
        except DaemonError as exc:
            if exc.err_type != "UnknownMethod":
                raise
            return {}
        return r if isinstance(r, dict) else {}

    async def rename_session(self, session_id, name):
        return await self._client.call("rename_session", session_id=session_id, name=name)

    async def note_user_interaction(self, session_id):
        return await self._client.call("note_user_interaction", session_id=session_id)

    async def set_autopilot_paused(self, session_id, paused):
        return await self._client.call("set_autopilot_paused", session_id=session_id, paused=paused)

    async def set_pr_autofix_paused(self, session_id, paused):
        # An old daemon answers UnknownMethod (DaemonError); the route maps it to 409
        # daemon_outdated.
        return await self._client.call("set_pr_autofix_paused", session_id=session_id, paused=paused)

    async def set_auto_archive_opt_out(self, session_id, opted_out):
        return await self._client.call(
            "set_auto_archive_opt_out", session_id=session_id, opted_out=opted_out)

    async def set_auto_resume_opt_out(self, session_id, opted_out):
        return await self._client.call(
            "set_auto_resume_opt_out", session_id=session_id, opted_out=opted_out)

    async def snooze_session(self, session_id, snooze, identity="system"):
        return await self._client.call("snooze_session", session_id=session_id,
                                       snooze=snooze, identity=identity)

    async def wake_session(self, session_id, *, cause="user", identity="system"):
        return bool(await self._client.call("wake_session", session_id=session_id,
                                            cause=cause, identity=identity))

    async def dismiss_suspected_complete(self, session_id: str) -> bool:
        return bool(await self._client.call("dismiss_suspected_complete", session_id=session_id))

    async def session_queue_move(self, session_id: str, op: str, position: int | None = None) -> bool:
        r = await self._client.call("session_queue_move", session_id=session_id, op=op, position=position)
        return r

    async def session_queue_cancel(self, session_id: str) -> bool:
        r = await self._client.call("session_queue_cancel", session_id=session_id)
        return r

    async def start_queued_now(self, session_id: str) -> str:
        try:
            # Blocks on the forced spawn (worktree create + agent start), so it gets
            # the spawn budget like create_session, not the 30s default.
            r = await self._client.call("start_queued_now", timeout=SPAWN_RPC_TIMEOUT,
                                        session_id=session_id)
        except DaemonError as exc:
            # AllAccountsBusy (the account ceiling "Start now" never overrides) must
            # reach the edge as its real type so the route can 409 with earliestReset.
            reconstructed = reconstruct_create_session_error(exc)
            if reconstructed is exc:
                raise
            raise reconstructed from exc
        return str(r)

    async def session_queue_positions(self) -> dict[str, int]:
        r = await self._client.call("session_queue_positions")
        return r if isinstance(r, dict) else {}

    async def maybe_start_queued(self) -> int:
        r = await self._client.call("maybe_start_queued")
        return r if isinstance(r, int) else 0

    async def interrupt(self, session_id):
        return await self._client.call("interrupt", session_id=session_id)

    async def stop_subagent(self, session_id, tool_use_id: str):
        return await self._client.call("stop_subagent", session_id=session_id,
                                       tool_use_id=tool_use_id)

    async def mcp_status_for(self, session_id):
        return await self._client.call("mcp_status_for", session_id=session_id)

    async def session_diff(self, session_id, *, summary: bool = False,
                           ignore_whitespace: bool = False) -> dict:
        """Proxy session_diff to the daemon that owns the worktree. An unknown session
        crosses the RPC as a DaemonError; re-raise it as the orchestrator's KeyError."""
        try:
            return await self._client.call("session_diff", timeout=WORKTREE_RPC_TIMEOUT,
                                           session_id=session_id, summary=summary,
                                           ignore_whitespace=ignore_whitespace)
        except DaemonError as exc:
            if exc.err_type == "KeyError":
                raise KeyError(exc.message) from exc
            raise

    async def session_files(self, session_id, *, q: str = "",
                            limit: int = worktree_files.DEFAULT_LIST_LIMIT) -> dict:
        """Proxy session_files to the daemon that owns the worktree; an unknown session
        is re-raised as the orchestrator's KeyError."""
        try:
            return await self._client.call("session_files", timeout=WORKTREE_RPC_TIMEOUT,
                                           session_id=session_id, q=q, limit=limit)
        except DaemonError as exc:
            if exc.err_type == "KeyError":
                raise KeyError(exc.message) from exc
            raise

    async def session_file(self, session_id, *, path: str) -> dict:
        """Proxy session_file to the daemon that owns the worktree. An unknown session is
        re-raised as KeyError and a refused read as FileAccessError with the code from
        the envelope's ``data`` — only the codes the edge maps; anything else stays a
        DaemonError rather than being invented into a 400/404."""
        return await self._worktree_read("session_file", session_id, path=path)

    async def session_file_search(self, session_id, *, q: str, regex: bool = False,
                                  limit: int = worktree_files.MAX_SEARCH_MATCHES) -> dict:
        """Proxy session_file_search (D-20) to the daemon that owns the worktree; errors
        are mapped as :meth:`session_file` (plus ``BAD_REGEX``)."""
        return await self._worktree_read("session_file_search", session_id, q=q,
                                         regex=regex, limit=limit)

    async def session_recovery_refs(self, session_id) -> dict:
        """Proxy session_recovery_refs (D-21) to the daemon that owns the session's
        clone; an unknown session is re-raised as KeyError, as :meth:`session_file`."""
        return await self._worktree_read("session_recovery_refs", session_id)

    async def _worktree_read(self, method: str, session_id, **params) -> dict:
        try:
            return await self._client.call(method, timeout=WORKTREE_RPC_TIMEOUT,
                                           session_id=session_id, **params)
        except DaemonError as exc:
            if exc.err_type == "KeyError":
                raise KeyError(exc.message) from exc
            code = (exc.data or {}).get("code")
            if exc.err_type == "FileAccessError" and code in (
                    worktree_files.PATH_OUTSIDE_WORKTREE, worktree_files.FILE_NOT_FOUND,
                    worktree_files.BAD_REGEX, worktree_files.BAD_QUERY,
                    worktree_files.SEARCH_FAILED):
                raise worktree_files.FileAccessError(code) from exc
            raise

    async def sent_files(self, session_id, tool_use_id: str) -> dict:
        """Proxy sent_files (#3487) to the daemon that owns the session — its replay
        and the files its ``SendUserFile`` call named are that host's. An unknown
        session is re-raised as KeyError and a missing call or unreadable history as
        SentFileError; an old daemon's UnknownMethod stays a DaemonError, which the
        route maps."""
        from server.sessions.sent_files import SENT_FILE_ERROR_CODES, SentFileError
        try:
            return await self._client.call("sent_files", timeout=WORKTREE_RPC_TIMEOUT,
                                           session_id=session_id, tool_use_id=tool_use_id)
        except DaemonError as exc:
            if exc.err_type == "KeyError":
                raise KeyError(exc.message) from exc
            code = (exc.data or {}).get("code")
            if exc.err_type == "SentFileError" and code in SENT_FILE_ERROR_CODES:
                raise SentFileError(code) from exc
            raise

    async def memory_file(self, session_id, *, path: str) -> dict:
        """Proxy memory_file (D-13 viewer) to the daemon that owns the session — its
        loaded set, worktree and config dir are that host's. An unknown session is
        re-raised as KeyError and a refusal as MemoryFileError; an old daemon's
        UnknownMethod (and any other code) stays a DaemonError, which the route maps."""
        try:
            return await self._client.call("memory_file", timeout=WORKTREE_RPC_TIMEOUT,
                                           session_id=session_id, path=path)
        except DaemonError as exc:
            if exc.err_type == "KeyError":
                raise KeyError(exc.message) from exc
            if (exc.err_type == "MemoryFileError"
                    and (exc.data or {}).get("code") == memory_files.MEMORY_FILE_UNKNOWN):
                raise memory_files.MemoryFileError(memory_files.MEMORY_FILE_UNKNOWN) from exc
            raise

    async def dev_servers(self, session_id) -> dict:
        """Proxy dev_servers (D-18) to the daemon that owns the session: its processes and
        its loopback are that host's. An unknown session is re-raised as KeyError; an old
        daemon's UnknownMethod stays a DaemonError, which the route maps."""
        try:
            return await self._client.call("dev_servers", timeout=DEV_SERVERS_RPC_TIMEOUT,
                                           session_id=session_id)
        except DaemonError as exc:
            if exc.err_type == "KeyError":
                raise KeyError(exc.message) from exc
            raise

    async def open_dev_server(self, session_id, *, port: int) -> dict:
        """Proxy open_dev_server (D-18) to the daemon that owns the session — its display
        and its loopback. An unknown session is re-raised as KeyError and a refusal as
        DevServerError with the envelope's code (known codes only); anything else stays
        a DaemonError."""
        try:
            return await self._client.call("open_dev_server", session_id=session_id,
                                           port=port)
        except DaemonError as exc:
            if exc.err_type == "KeyError":
                raise KeyError(exc.message) from exc
            code = (exc.data or {}).get("code")
            if exc.err_type == "DevServerError" and code in dev_servers.DEV_SERVER_CODES:
                raise dev_servers.DevServerError(code) from exc
            raise

    async def worktree_preflight(self, session_id) -> dict:
        """Proxy worktree_preflight (D-19) to the daemon that owns the session's worktree.
        An unknown session is re-raised as KeyError; an old daemon's UnknownMethod stays
        a DaemonError, which the route maps."""
        try:
            return await self._client.call("worktree_preflight", timeout=WORKTREE_RPC_TIMEOUT,
                                           session_id=session_id)
        except DaemonError as exc:
            if exc.err_type == "KeyError":
                raise KeyError(exc.message) from exc
            raise

    async def _worktree_control(self, method: str, session_id, **kwargs) -> dict:
        """Discard / Repair (D-19) on the owning daemon. An unknown session is re-raised
        as KeyError and a refusal as WorktreeControlError with the envelope's code and
        extras (known codes only); anything else stays a DaemonError."""
        try:
            return await self._client.call(method, timeout=WORKTREE_CONTROL_RPC_TIMEOUT,
                                           session_id=session_id, **kwargs)
        except DaemonError as exc:
            if exc.err_type == "KeyError":
                raise KeyError(exc.message) from exc
            data = dict(exc.data or {})
            code = data.pop("code", None)
            if (exc.err_type == "WorktreeControlError"
                    and code in worktree_controls.WORKTREE_CONTROL_CODES):
                raise worktree_controls.WorktreeControlError(code, data) from exc
            raise

    async def discard_worktree(self, session_id, *, identity: str = SYSTEM_IDENTITY,
                               via: str | None = None) -> dict:
        """The verified caller travels with the call: the owning daemon writes the audit
        row, because a discard it finishes after this edge is gone has no other writer."""
        return await self._worktree_control("discard_worktree", session_id,
                                            identity=identity, via=via)

    async def repair_worktree(self, session_id, *, identity: str = SYSTEM_IDENTITY,
                              via: str | None = None) -> dict:
        return await self._worktree_control("repair_worktree", session_id,
                                            identity=identity, via=via)

    async def sandbox_facts(self, session_id, *, refresh: bool = False) -> dict:
        """Proxy sandbox_facts (D-23) to the daemon that owns the session. An unknown
        session is re-raised as KeyError; an old daemon's UnknownMethod stays a
        DaemonError, which the route maps."""
        try:
            return await self._client.call("sandbox_facts", timeout=SANDBOX_FACTS_RPC_TIMEOUT,
                                           session_id=session_id, refresh=refresh)
        except DaemonError as exc:
            if exc.err_type == "KeyError":
                raise KeyError(exc.message) from exc
            raise

    async def sandbox_host_readiness(self) -> dict:
        """This daemon's ``{ok, reason}`` sandbox readiness (D-23), for a move's target
        preflight. An old daemon's UnknownMethod stays a DaemonError; the move refuses."""
        return await self._client.call("sandbox_host_readiness",
                                       timeout=SANDBOX_FACTS_RPC_TIMEOUT)

    async def set_session_sandbox(self, session_id, enabled: bool, *,
                                  identity: str = SYSTEM_IDENTITY,
                                  via: str | None = None) -> dict:
        """The toggle (D-23) on the owning daemon, with the verified caller: the daemon
        writes the audit row. An unknown session is re-raised as KeyError and a refusal
        as SandboxError (known codes only); anything else stays a DaemonError."""
        try:
            return await self._client.call(
                "set_session_sandbox", timeout=SANDBOX_TOGGLE_RPC_TIMEOUT,
                session_id=session_id, enabled=enabled, identity=identity, via=via)
        except DaemonError as exc:
            if exc.err_type == "KeyError":
                raise KeyError(exc.message) from exc
            data = exc.data or {}
            if exc.err_type == "SandboxError" and data.get("code") in sandbox.SANDBOX_CODES:
                raise sandbox.SandboxError(data["code"], data.get("reason")) from exc
            raise

    async def fork_session(self, session_id, *, at_turn_id: str | None, mode: str,
                           request_id: str, prefill: str | None = None,
                           identity: str = SYSTEM_IDENTITY,
                           launched_by_human: bool = False) -> dict:
        """Proxy fork_session (D-8) to the daemon that owns the source, with
        ``FORK_RPC_TIMEOUT``. An unknown session is re-raised as KeyError, a blocked
        model as ModelBlockedError, an account refusal as AllAccountsBusy, and a
        refusal as ForkError / ForkWorktreeError with the envelope's code — only known
        codes; anything else stays a DaemonError."""
        from viberpit import worktrees
        from server.sessions import fork as fk
        # Sent only when True (byte-identical otherwise); a daemon that predates it
        # forks without the marker, so the fork is simply not Claude-in-Chrome eligible.
        marker = {"launched_by_human": True} if launched_by_human else {}
        while True:
            try:
                return await self._client.call(
                    "fork_session", timeout=FORK_RPC_TIMEOUT, session_id=session_id,
                    at_turn_id=at_turn_id, mode=mode, request_id=request_id,
                    prefill=prefill, identity=identity, **marker)
            except DaemonError as exc:
                if (marker and exc.err_type == "TypeError"
                        and "'launched_by_human'" in exc.message):
                    marker = {}
                    continue
                err = exc
                break
        if err.err_type == "KeyError":
            raise KeyError(err.message) from err
        if err.err_type == "ModelBlockedError":
            raise ModelBlockedError((err.data or {}).get("model", err.message)) from err
        if err.err_type in ("AllAccountsBusy", "PreflightFailed"):
            raise reconstruct_create_session_error(err) from err
        code = (err.data or {}).get("code")
        if err.err_type == "ForkError" and code in fk.FORK_CODES:
            raise fk.ForkError(code, err.message) from err
        if err.err_type == "ForkWorktreeError" and code in worktrees.FORK_WORKTREE_CODES:
            raise worktrees.ForkWorktreeError(err.message, code) from err
        raise err

    async def _transfer_call(self, method: str, **params):
        """One D-17 move step on this daemon. A MoveError envelope comes back as
        ``session_move.MoveError`` with its code and extras; an unknown session as
        KeyError; anything else stays a DaemonError."""
        from server.sessions.session_move import MoveError
        try:
            return await self._client.call(method, timeout=TRANSFER_RPC_TIMEOUT, **params)
        except DaemonError as exc:
            if exc.err_type == "MoveError":
                raise MoveError.from_error_data(exc.message, exc.data) from exc
            if exc.err_type == "KeyError":
                raise KeyError(exc.message) from exc
            raise

    async def transfer_preflight(self, session_id: str) -> dict:
        return await self._transfer_call("transfer_preflight", session_id=session_id)

    async def transfer_export(self, session_id: str, *, target: str, carry_dirty: bool = False,
                              stop_background: bool = False) -> dict:
        return await self._transfer_call(
            "transfer_export", session_id=session_id, target=target,
            carry_dirty=carry_dirty, stop_background=stop_background)

    async def transfer_import(self, session_id: str, manifest: dict | None = None, *,
                              source: str | None = None, local: bool = False) -> dict:
        return await self._transfer_call(
            "transfer_import", session_id=session_id, manifest=manifest, source=source,
            local=local)

    async def transfer_finalize(self, session_id: str, manifest: dict | None = None, *,
                                owner: str) -> dict:
        return await self._transfer_call(
            "transfer_finalize", session_id=session_id, manifest=manifest, owner=owner)

    async def rewind_session(self, session_id, *, to_turn_id: str, mode: str,
                             request_id: str, dry_run: bool = False,
                             identity: str = SYSTEM_IDENTITY) -> dict:
        """Proxy rewind_session (D-9) to the daemon that owns the session, with
        ``REWIND_RPC_TIMEOUT``. An unknown session is re-raised as KeyError and a
        refusal as RewindError with the envelope's code (and CLI reason) — only known
        codes; anything else stays a DaemonError."""
        try:
            return await self._client.call(
                "rewind_session", timeout=REWIND_RPC_TIMEOUT, session_id=session_id,
                to_turn_id=to_turn_id, mode=mode, request_id=request_id, dry_run=dry_run,
                identity=identity)
        except DaemonError as exc:
            raise _rewind_error(exc) from exc

    async def undo_rewind(self, session_id, rewind_id: str,
                          identity: str = SYSTEM_IDENTITY) -> dict:
        """Proxy undo_rewind (D-9) to the owning daemon; errors as ``rewind_session``."""
        try:
            return await self._client.call(
                "undo_rewind", timeout=REWIND_RPC_TIMEOUT, session_id=session_id,
                rewind_id=rewind_id, identity=identity)
        except DaemonError as exc:
            raise _rewind_error(exc) from exc

    async def mcp_reconnect(self, session_id, server: str):
        """The daemon answers an error-shaped dict (exceptions do not survive the RPC hop
        as their own types); re-raise the orchestrator's LookupError / ValueError here."""
        r = await self._client.call("mcp_reconnect", session_id=session_id, server=server)
        if isinstance(r, dict) and "error" in r:
            if r["error"] == "not_live":
                raise LookupError(session_id)
            raise ValueError(r.get("message") or "reconnect failed")
        return r

    async def mcp_toggle(self, session_id, server: str, enabled: bool):
        """Error-shaped daemon reply re-raised as LookupError / ValueError (see mcp_reconnect)."""
        r = await self._client.call("mcp_toggle", session_id=session_id, server=server,
                                    enabled=enabled)
        if isinstance(r, dict) and "error" in r:
            if r["error"] == "not_live":
                raise LookupError(session_id)
            raise ValueError(r.get("message") or "toggle failed")
        return r

    async def reconnect_mcp_everywhere(self, server: str, statuses: list[str]):
        r = await self._client.call("reconnect_mcp_everywhere", server=server, statuses=statuses)
        return r if isinstance(r, int) else 0

    async def set_permission_mode(self, session_id, mode):
        return await self._client.call("set_permission_mode", session_id=session_id, mode=mode)

    async def cancel_queued(self, session_id, index):
        return await self._client.call("cancel_queued", session_id=session_id, index=index)

    async def send_queued_now(self, session_id, index):
        return await self._client.call("send_queued_now", session_id=session_id, index=index)

    async def resolve_permission(self, session_id, perm_id, decision, identity,
                                 message: str | None = None):
        # ``message`` only when set: an older daemon's handler has no such parameter.
        extra = {} if message is None else {"message": message}
        return await self._client.call("resolve_permission", session_id=session_id, perm_id=perm_id,
                                        decision=decision, identity=identity, **extra)

    async def answer_question(self, session_id, question_id, selected, identity, mode="option"):
        return await self._client.call("answer_question", session_id=session_id, question_id=question_id,
                                        selected=selected, identity=identity, mode=mode)

    async def transcript_path(self, session_id):
        return await self._client.call("transcript_path", session_id=session_id)

    async def transcript_source(self, session_id) -> tuple[str | None, str | None]:
        """``(path, until_uuid)`` for a replay (see the orchestrator). The edge then
        reads the file itself, as it does for ``transcript_path``. A daemon that
        predates this RPC has no forks, so its own ``transcript_path`` is the answer."""
        try:
            path, until_uuid = await self._client.call("transcript_source",
                                                       session_id=session_id)
        except DaemonError as exc:
            if exc.err_type != "UnknownMethod":
                raise
            return await self.transcript_path(session_id), None
        return path, until_uuid

    async def pending_questions(self, session_id):
        return await self._client.call("pending_questions", session_id=session_id)

    async def orphaned_interaction(self, session_id):
        return await self._client.call("orphaned_interaction", session_id=session_id)

    async def pop_pending_initial_prompt(self, session_id):
        return await self._client.call("pop_pending_initial_prompt", session_id=session_id)

    async def repark_pending_initial_prompt(self, session_id, prompt):
        return await self._client.call("repark_pending_initial_prompt",
                                        session_id=session_id, prompt=prompt)

    async def post_notice(self, identity: str, notice: dict) -> bool:
        """Deliver a proactive watch notice into identity's assistant drawer, via
        the daemon (Task 8.4). See SessionOrchestrator.post_notice."""
        return bool(await self._client.call("post_notice", identity=identity, notice=notice))

    async def command_catalog(self, session_id):
        return await self._client.call("command_catalog", session_id=session_id)

    async def run_command(self, session_id, name, args, identity=SYSTEM_IDENTITY):
        """Proxy run_command, faithfully reconstituting the in-process error contract.

        The daemon-side orchestrator.run_command raises ``KeyError(name)`` for an
        unknown command, and ws.py distinguishes that ("unknown command" chip) from a
        generic failure ("command failed") solely by the exception *type*. But an
        exception's type doesn't survive the RPC boundary — it collapses to a
        DaemonError whose ``err_type`` carries the original class name. Re-raise a
        KeyError so the remote path renders identically to the local one; any other
        DaemonError propagates unchanged (still the generic-failure branch)."""
        try:
            return await self._client.call("run_command", session_id=session_id, name=name, args=args,
                                           identity=identity)
        except DaemonError as exc:
            if exc.err_type == "KeyError":
                raise KeyError(exc.message) from exc
            raise

    async def set_model_for_session(
        self, session_id: str, model: str | None, *, when: str = "now",
        identity: str = SYSTEM_IDENTITY,
        reasoning_effort: str | None | _EffortUnchanged = EFFORT_UNCHANGED,
    ) -> bool:
        """Proxy set_model_for_session, reconstituting the in-process error contract.

        ``ModelBlockedError`` is the whole point of the round trip: `session_actions`
        turns it into the 409 MODEL_BLOCKED response, and a bare DaemonError would
        surface as a 500 instead.

        ``reasoning_effort`` crosses the wire only when set: the sentinel is not
        JSON, and a daemon that predates the kwarg keeps accepting every ordinary
        switch."""
        effort_kw = ({} if isinstance(reasoning_effort, _EffortUnchanged)
                     else {"reasoning_effort": reasoning_effort})
        try:
            return bool(await self._client.call(
                "set_model_for_session", session_id=session_id, model=model,
                when=when, identity=identity, **effort_kw))
        except DaemonError as exc:
            if exc.err_type == "ModelBlockedError":
                raise ModelBlockedError(exc.message) from exc
            raise _settings_error(exc) from exc

    async def set_fast_mode(self, session_id, enabled: bool, *,
                            identity: str = SYSTEM_IDENTITY) -> dict:
        """Proxy set_fast_mode (D-14) to the daemon that owns the session. An unknown
        session is re-raised as KeyError and a refusal as SettingsError with the
        envelope's code — only known codes; anything else stays a DaemonError."""
        try:
            return await self._client.call("set_fast_mode", session_id=session_id,
                                           enabled=enabled, identity=identity)
        except DaemonError as exc:
            raise _settings_error(exc) from exc

    async def set_remote_control(self, session_id, enabled: bool, *,
                                 identity: str = SYSTEM_IDENTITY) -> dict:
        """Proxy set_remote_control to the daemon that owns the session. An unknown
        session is re-raised as KeyError and a refusal as RemoteControlError with the
        envelope's code — only known codes; anything else stays a DaemonError."""
        try:
            return await self._client.call("set_remote_control", session_id=session_id,
                                           enabled=enabled, identity=identity,
                                           timeout=REMOTE_CONTROL_RPC_TIMEOUT)
        except DaemonError as exc:
            raise _remote_control_error(exc) from exc

    # --- remote sessions (plan 2026-11-25): Remote Control sessions started outside
    # ViberPit. Never per-session routed: the fleet sends them to the primary, the only
    # daemon that may use the accounts' claude.ai logins.

    async def _remote_sessions_call(self, method: str, **params) -> Any:
        try:
            return await self._client.call(method, **params,
                                           timeout=REMOTE_SESSIONS_RPC_TIMEOUT)
        except DaemonError as exc:
            raise _remote_sessions_error(exc) from exc

    async def remote_sessions_list(self) -> dict:
        """``{enabled, sessions, accounts}`` from the primary daemon."""
        return await self._remote_sessions_call("remote_sessions_list")

    async def remote_control_machine_ids(self) -> dict:
        """``{host, machineIds: {id: source}}``: the Remote Control machine ids this
        daemon's host carries (``remote_sessions.machines.local_payload``). Any daemon
        answers, not only the primary."""
        return await self._remote_sessions_call("remote_control_machine_ids")

    async def remote_machine_hosts(self) -> dict[str, str]:
        """``{machine_id: host name}`` for this one daemon's host."""
        from server.remote_sessions import machines
        payload = await self.remote_control_machine_ids()
        host = payload.get("host") if isinstance(payload, dict) else None
        return machines.merge_hosts([(host, payload)])

    async def remote_session_open(self, session_id: str):
        """A live :class:`~server.remote_sessions.view.RemoteSessionView`: the bus
        stream ``remote:<id>`` is joined BEFORE the snapshot RPC, so no event falls
        between them."""
        from server.remote_sessions.service import stream_id
        from server.remote_sessions.view import RemoteSessionView
        live, release = self._client.subscribe_with_release(stream_id(session_id))
        try:
            snap = await self._remote_sessions_call("remote_session_open",
                                                    session_id=session_id)
        except BaseException:
            release()
            raise

        async def _touch() -> dict:
            return await self._remote_sessions_call("remote_session_touch",
                                                    session_id=session_id)

        return RemoteSessionView(snap if isinstance(snap, dict) else {}, live, release, _touch)

    async def remote_session_prompt(self, session_id: str, text: str) -> dict:
        return await self._remote_sessions_call("remote_session_prompt",
                                                session_id=session_id, text=text)

    async def remote_session_answer(self, session_id: str, ask_id: str, **answer) -> dict:
        return await self._remote_sessions_call("remote_session_answer",
                                                session_id=session_id, ask_id=ask_id, **answer)

    async def remote_session_archive(self, session_id: str) -> dict:
        return await self._remote_sessions_call("remote_session_archive",
                                                session_id=session_id)

    async def remote_session_delete(self, session_id: str) -> dict:
        return await self._remote_sessions_call("remote_session_delete",
                                                session_id=session_id)

    async def remote_sessions_sync(self, *, owned: list, failed: list) -> dict:
        """The edge's archive-sync round on the primary: ``{archive: [{vpId, how, key}]}``
        (``RemoteSessionsService.sync_owned``). An older daemon raises its UnknownMethod
        DaemonError."""
        return await self._remote_sessions_call("remote_sessions_sync",
                                                owned=owned, failed=failed)

    async def remote_session_retire(self, *, account: str | None, url: str) -> dict:
        """Delete a permanently deleted worker session's claude.ai session, on the
        primary (``RemoteSessionsService.retire_deleted``; best effort there)."""
        return await self._remote_sessions_call("remote_session_retire",
                                                account=account, url=url)

    async def apply_remote_control_default(self, enabled: bool) -> dict:
        """Proxy apply_remote_control_default to this daemon: ``{sessions, failed}``.
        Each session's request is bounded on the daemon; they run concurrently."""
        return await self._client.call("apply_remote_control_default", enabled=enabled,
                                       timeout=REMOTE_CONTROL_RPC_TIMEOUT)

    async def set_output_style(self, session_id, style: str | None, *,
                               identity: str = SYSTEM_IDENTITY) -> dict:
        """Proxy set_output_style (D-16a) to the daemon that owns the session. Errors
        are rebuilt as for ``set_fast_mode``: KeyError, SettingsError with a known
        code, else the DaemonError (an old daemon's ``UnknownMethod``)."""
        try:
            return await self._client.call("set_output_style", session_id=session_id,
                                           style=style, identity=identity)
        except DaemonError as exc:
            raise _settings_error(exc) from exc

    async def set_mcp_tool(self, session_id, server: str, tool: str, enabled: bool, *,
                           identity: str = SYSTEM_IDENTITY) -> list[dict]:
        """Proxy set_mcp_tool (D-16b) to the daemon that owns the session. Errors are
        rebuilt as for ``set_fast_mode``: KeyError, SettingsError with a known code, else
        the DaemonError (an old daemon's ``UnknownMethod``)."""
        try:
            return await self._client.call("set_mcp_tool", session_id=session_id,
                                           server=server, tool=tool, enabled=enabled,
                                           identity=identity)
        except DaemonError as exc:
            raise _settings_error(exc) from exc

    async def resolve_model_approval(self, session_id: str, decision: str, *,
                                     model: str | None = None,
                                     identity: str) -> "SessionRecord":
        """Proxy resolve_model_approval, reconstituting the in-process error contract.

        The orchestrator raises ``KeyError`` (unknown session), ``ValueError``
        (nothing pending / bad decision), or ``ModelBlockedError`` (the counter-offered
        model is blocked by policy). All three collapse to a DaemonError at the RPC
        boundary; re-raise the original types so the API endpoint sees the same
        exceptions on both code paths."""
        try:
            r = await self._client.call("resolve_model_approval", session_id=session_id,
                                        decision=decision, model=model, identity=identity)
        except DaemonError as exc:
            if exc.err_type == "KeyError":
                raise KeyError(exc.message) from exc
            if exc.err_type == "ValueError":
                raise ValueError(exc.message) from exc
            if exc.err_type == "ModelBlockedError":
                raise ModelBlockedError(exc.message) from exc
            if exc.err_type == "PreflightFailed":
                raise reconstruct_create_session_error(exc) from exc
            raise
        return SessionRecord.from_dict(r["session"])

    @rpc_deadline
    async def latest_suggestions(self, session_id: str, *,
                                 timeout: float | None = None) -> list[str]:
        r = await self._client.call("latest_suggestions", session_id=session_id,
                                    timeout=timeout)
        return r if isinstance(r, list) else []

    async def generate_suggestions_now(self, session_id: str) -> list[str]:
        r = await self._client.call("generate_suggestions_now", session_id=session_id)
        return r if isinstance(r, list) else []

    @rpc_deadline
    async def latest_summary(self, session_id: str, *, viewing: bool = False,
                             timeout: float | None = None) -> str:
        r = await self._client.call("latest_summary", session_id=session_id, viewing=viewing,
                                    timeout=timeout)
        return r if isinstance(r, str) else ""

    @rpc_deadline
    async def latest_suggestions_many(self, session_ids: list[str], *,
                                      timeout: float | None = None) -> dict[str, list[str]]:
        """Batched :meth:`latest_suggestions` (deadline pushed in, never raced)."""
        r = await self._client.call("latest_suggestions_many",
                                    session_ids=list(session_ids), timeout=timeout)
        return r if isinstance(r, dict) else {}

    @rpc_deadline
    async def latest_summary_many(self, session_ids: list[str], *, viewing: bool = False,
                                  timeout: float | None = None) -> dict[str, str]:
        """Batched :meth:`latest_summary` (deadline pushed in, never raced)."""
        r = await self._client.call("latest_summary_many", session_ids=list(session_ids),
                                    viewing=viewing, timeout=timeout)
        return r if isinstance(r, dict) else {}

    async def list_archived(self):
        rows = await self._client.call("list_archived")
        normalized = []
        for row in rows:
            item = dict(row)
            # One rolling-upgrade window: an old daemon has neither ``engine``
            # nor the engine-neutral session-id key. Normalize at this internal
            # RPC boundary so the browser sees only the current public contract.
            item["engine"] = parse_agent_engine(
                item["engine"] if "engine" in item else AgentEngine.CLAUDE_CODE
            ).value
            if "engineSessionId" not in item:
                item["engineSessionId"] = item.get("claudeSessionId")
            item.setdefault("reasoningEffort", None)
            # #947 (FR-404/FR-405): provenance + delete state, absent from an old daemon.
            item.setdefault("archivedBy", None)
            item.setdefault("archiveReason", None)
            item.setdefault("deleteState", None)
            item.pop("claudeSessionId", None)
            normalized.append(item)
        return normalized

    async def unarchive(self, session_id):
        r = await self._client.call("unarchive", session_id=session_id)
        return SessionRecord.from_dict(r["session"]) if r["session"] is not None else None

    async def adopt_session(self, claude_session_id, identity):
        r = await self._client.call(
            "adopt_session", claude_session_id=claude_session_id, identity=identity)
        return SessionRecord.from_dict(r["record"]), r["metadata"]

    async def transcript_events(self, session_id, *, max_turns: int | None = 20):
        r = await self._client.call("transcript_events", session_id=session_id,
                                    max_turns=max_turns)
        return r["events"]

    async def resolve_transcript_path(self, session_id):
        """Resolve a transcript path via the daemon — unlike transcript_path (in-memory
        driver state only), this includes the DB-glob fallback, so archived sessions
        resolve too. Search and transcript replay both depend on that."""
        return await self._client.call("resolve_transcript_path", session_id=session_id)

    async def has_transcript(self, session_id) -> bool:
        """Whether the session has readable history, for either engine, via the daemon.

        Must be an RPC and not an edge-side `resolve_transcript_path(...) is not None`:
        a Codex session's history is only reachable from the app-server on its OWN
        host, so only the owning daemon can answer. Coerced to bool so a daemon that
        predates this RPC (returning None mid-deploy) reads as "no transcript" — the
        pre-existing 404 — rather than as a truthy object."""
        return bool(await self._client.call("has_transcript", session_id=session_id))

    async def attachment_put(self, session_id, *, sha256: str, media_type: str, data_b64: str) -> dict:
        """Push one attachment's bytes to this daemon; ``session_id`` only routes the call through the fleet layer and is never sent."""
        try:
            return await self._client.call(
                "attachment_put", sha256=sha256, media_type=media_type, data_b64=data_b64)
        except DaemonError as exc:
            # A refused put reaches the edge as its real type (AttachmentRefused).
            reconstructed = reconstruct_create_session_error(exc)
            if reconstructed is exc:
                raise
            raise reconstructed from exc

    async def attachment_bytes(self, session_id, *, sha256: str, media_type: str) -> dict | None:
        """Fetch one attachment's bytes from this daemon; ``session_id`` only routes the call through the fleet layer and is never sent."""
        return await self._client.call("attachment_bytes", sha256=sha256, media_type=media_type)

    async def attachment_has(self, session_id, *, sha256: str, media_type: str) -> dict:
        """Ask whether this daemon holds the blob on disk; ``session_id`` only routes the call through the fleet layer and is never sent."""
        return await self._client.call("attachment_has", sha256=sha256, media_type=media_type)

    async def transcript_window(self, session_id, *, before=None, limit=None, timeout_s=None):
        """Windowed transcript replay via the daemon's transcript_window RPC.

        The daemon resolves the path AND replays it in-process, sharing the
        response shape (events / earliestTurn / totalTurns) that the transcript_window
        RPC handler builds — the edge never reads the transcript file itself, so this
        is correct even when the daemon lives on a different host than the edge.
        limit=None → full transcript. Returns None when no transcript is found.

        ``timeout_s`` (the export path's larger replay ceiling) is forwarded to the
        daemon ONLY when set, so the RPC shape is unchanged for every other caller.
        The client-side RPC deadline is widened past it — otherwise the edge would
        give up before the daemon's own ceiling ever fires.
        """
        from server.sessions.replay import ReplayWindow
        extra = {} if timeout_s is None else {"timeout_s": timeout_s,
                                              "timeout": timeout_s + 10.0}
        r = await self._client.call("transcript_window", session_id=session_id,
                                    before=before, limit=limit, **extra)
        if r is None:
            return None
        return ReplayWindow(events=r["events"], earliest_turn=r["earliestTurn"],
                            total_turns=r["totalTurns"])

    async def engine_replay_window(self, session_id, *, drop_incomplete_turn: bool = False,
                                   turn_started_at: float | None = None):
        """Attach-path replay for an engine with no transcript file, via the daemon.

        Same response shape and same None-means-no-history contract as
        ``transcript_window``; the extra arguments are the two the attach needs and
        that ``transcript_window`` deliberately does not carry (see the orchestrator
        method). The daemon owns the engine adapter — a Codex thread can only be read
        by the app-server that holds it, which is on the daemon host, never the edge.
        """
        from server.sessions.replay import ReplayWindow
        r = await self._client.call("engine_replay_window", session_id=session_id,
                                    drop_incomplete_turn=drop_incomplete_turn,
                                    turn_started_at=turn_started_at)
        if r is None:
            return None
        return ReplayWindow(events=r["events"], earliest_turn=r["earliestTurn"],
                            total_turns=r["totalTurns"])

    async def transcript_search_text(self, session_id: str) -> str:
        """Return transcript text for search matching, via the daemon RPC — the
        edge never reads the transcript file itself (cross-host safe)."""
        r = await self._client.call("transcript_search_text", session_id=session_id)
        return r if isinstance(r, str) else ""

    async def transcript_search(self, session_id: str, q: str, limit: int) -> dict:
        """In-session transcript search (D-11), run on the daemon that owns the
        session's replay. An unknown session is re-raised as the orchestrator's
        KeyError; an old daemon's UnknownMethod stays a DaemonError (the route maps
        it to ``daemon_outdated``)."""
        try:
            return await self._client.call("transcript_search", session_id=session_id,
                                           q=q, limit=limit)
        except DaemonError as exc:
            if exc.err_type == "KeyError":
                raise KeyError(exc.message) from exc
            raise

    @rpc_deadline
    async def usage(self, name, *, timeout: float | None = None):
        try:
            r = await self._client.call("usage", name=name,
                                        timeout=USAGE_RPC_TIMEOUT if timeout is None else timeout)
        except DaemonUnavailable:
            # Wedged/slow daemon → treat as unknown usage rather than 500 the caller.
            # INFO, not WARNING (#1684): a real pool wedge is already reported, once and
            # throttled, by the client's own `_note_pool_timeout`; an isolated connection
            # blip here is absorbed by `_safe_usage`'s stale-ledger fallback (which logs
            # its own INFO line) and self-heals on the next poll. An unthrottled WARNING
            # per affected account per RPC just duplicated that signal at the wrong
            # severity, which is what made the error-triage bot re-file this as a
            # recurring incident for weeks over a condition nobody needed to act on.
            log.info("usage RPC for %s unavailable — returning None", name)
            return None
        return QuotaSnapshot.from_dict(r["usage"]) if r["usage"] is not None else None

    async def pending_permissions(self, session_id):
        return await self._client.call("pending_permissions", session_id=session_id)

    async def active_session_count(self):
        return await self._client.call("active_session_count")

    @rpc_deadline
    async def probe_mcp(self, account=None, *, timeout: float | None = 45.0):
        """No-prompt MCP probe on that host. ``timeout`` is the caller's deadline pushed INTO
        the RPC (see server.sessions.facade.call_with_deadline); the default exceeds the
        probe's own 33 s budget so the host's skipped list, not the transport, reports it."""
        return await self._client.call("probe_mcp", account=account, timeout=timeout)

    @rpc_deadline
    async def list_browsers(self, refresh: bool = False, *, timeout: float | None = 75.0):
        """Browser directory on that host. The default exceeds a probe's worst case (~62 s)."""
        return await self._client.call("list_browsers", refresh=refresh, timeout=timeout)

    async def live_session_load(self):
        return await self._client.call("live_session_load")

    async def live_session_counts(self):
        return await self._client.call("live_session_counts")

    async def copilot_add_start(self, account: str) -> dict:
        """Start the GitHub device-flow login for a copilot account, via the daemon."""
        return await self._client.call("copilot_add_start", account=account)

    async def copilot_add_status(self, account: str) -> dict:
        """Return the current device-flow auth state for a copilot account, via the daemon."""
        return await self._client.call("copilot_add_status", account=account)

    async def copilot_add_cancel(self, account: str) -> dict:
        """Cancel an in-flight device-flow login for a copilot account, via the daemon."""
        return await self._client.call("copilot_add_cancel", account=account)

    async def process_quota_refresh(
        self, account: str, *, force: bool = False, persist: bool = True
    ) -> dict | None:
        """Fresh-enough Copilot/Codex quota (a snapshot dict or None), via the daemon."""
        return await self._client.call(
            "process_quota_refresh", account=account, force=force, persist=persist
        )

    async def codex_models(self, account: str, refresh: bool = False) -> dict:
        """Model options for an OpenAI account, from the daemon's app-server."""
        return await self._client.call("codex_models", account=account, refresh=refresh)

    async def codex_account_status(
        self, account: str, *, persist: bool = True, force: bool = False
    ) -> dict:
        """Quota, runner count and auth health for an OpenAI account, via the daemon."""
        return await self._client.call(
            "codex_account_status", account=account, persist=persist, force=force
        )

    async def codex_validate_model(
        self, account: str, model: str | None, effort: str | None
    ) -> dict:
        """Validate a (model, effort) pair on the host that owns the app-server."""
        return await self._client.call(
            "codex_validate_model", account=account, model=model, effort=effort
        )

    async def creds_sync(
        self, envelopes: list[dict], lease_s: float,
        mcp_bundles: dict | None = None, mcp_drop: list[str] | None = None,
        rc_envelopes: list[dict] | None = None,
        store_view: dict | None = None, primary: str | None = None,
        ledger_acked_seq: int | None = None, store_digest: str | None = None,
    ) -> dict:
        """Push the primary's Claude credential envelopes to this runner (#2629), and with
        them the shared MCP store's public view and the grant reconcile's purge keys (#3287).

        The MCP fields go on the wire only when not None, so a caller with nothing to send
        leaves the request exactly as an old daemon expects it. The response may carry
        ``mcp_offers`` (a runner's terminal logins); an old runner returns none.

        ``rc_envelopes`` (the Remote Control envelopes) likewise goes on the wire only when
        not None; a runner that holds any answers ``rc_acks``.

        ``store_view`` (the primary's non-secret account store view, with its ``digest``),
        ``primary`` (the edge's hostname, for the runner's sentinel) and ``ledger_acked_seq``
        (the highest runner ledger-journal seq the primary has applied) likewise go on the wire
        only when not None, as does ``store_digest`` (the edge's current view digest, sent every
        tick so the runner renews its view lease; an old runner ignores it). A new runner
        answers ``store_digest`` (the view it holds) and ``ledger_deltas`` (its pending journal
        records); an old runner answers neither.
        """
        extra: dict = {}
        if rc_envelopes is not None:
            extra["rc_envelopes"] = rc_envelopes
        if mcp_bundles is not None:
            extra["mcp_bundles"] = mcp_bundles
        if mcp_drop is not None:
            extra["mcp_drop"] = mcp_drop
        if store_view is not None:
            extra["store_view"] = store_view
        if primary is not None:
            extra["primary"] = primary
        if ledger_acked_seq is not None:
            extra["ledger_acked_seq"] = ledger_acked_seq
        if store_digest is not None:
            extra["store_digest"] = store_digest
        return await self._client.call("creds_sync", envelopes=envelopes, lease_s=lease_s, **extra)

    async def codex_invalidate_credentials(self, account: str) -> dict:
        """Drop this daemon's cached Codex credentials for an account."""
        return await self._client.call("codex_invalidate_credentials", account=account)

    async def plugin_op(self, op: str, args: dict) -> dict:
        """One Claude plugin/marketplace op on this daemon's host (D-16c). The deadline is
        ``plugin_cli.rpc_timeout_s`` (every CLI run the op may make, plus transport), enforced by httpx (never cancelled from outside). An
        old daemon answers UnknownMethod, which ``plugin_cli.host_outcome`` reports as
        ``daemon_outdated``."""
        from server.library.plugin_cli import rpc_timeout_s
        return await self._client.call("plugin_op", op=op, args=args, timeout=rpc_timeout_s(op, args))

    async def plugin_op_everywhere(self, op: str, args: dict) -> list[dict]:
        """Remote mode without a fleet: the one daemon is this host's."""
        from server.hostname import self_host_name
        from server.library.plugin_cli import host_outcome
        return [await host_outcome(self_host_name(), self.plugin_op(op, args))]

    async def reload_plugins_live(self, hold_on_cache_impact: bool = True) -> list[dict]:
        """Live-reload plugins in this daemon's sessions (D-16c residuals, #3314). The
        deadline is ``plugin_reload.RELOAD_RPC_TIMEOUT_S`` (the per-session control timeout
        plus transport); an old daemon answers UnknownMethod (``daemon_outdated``)."""
        from server.sessions.plugin_reload import RELOAD_RPC_TIMEOUT_S
        return await self._client.call("reload_plugins_live",
                                       hold_on_cache_impact=hold_on_cache_impact,
                                       timeout=RELOAD_RPC_TIMEOUT_S)

    async def reload_plugins_everywhere(self, hold_on_cache_impact: bool = True) -> list[dict]:
        """Remote mode without a fleet: the one daemon is this host's."""
        from server.hostname import self_host_name
        from server.sessions.plugin_reload import host_rows
        return await host_rows(self_host_name(),
                               self.reload_plugins_live(hold_on_cache_impact=hold_on_cache_impact))

    async def refine_prompt_codex(
        self, account: str, prompt: str, *, timeout_s: float | None = None,
    ) -> str | None:
        """One-shot Codex-native prompt refinement, run on the daemon that owns
        the account's app-server (see ``SessionOrchestrator.refine_prompt_codex``).

        ``timeout_s`` is forwarded to the daemon ONLY when set (its own default —
        matching the Claude path's ``REFINE_TIMEOUT_S`` — applies otherwise) and is
        NOT the RPC's native ``timeout=``: the daemon's own turn-collection loop must
        stay bounded even if the client-side deadline fires first, or a wedged Codex
        turn would keep running (and its thread open) after the caller gave up. The
        client-side RPC deadline is widened past it for the same reason
        ``transcript_window`` widens its own — the edge must not give up before the
        daemon's own ceiling ever fires.
        """
        extra = {} if timeout_s is None else {"timeout_s": timeout_s,
                                              "timeout": timeout_s + 10.0}
        return await self._client.call(
            "refine_prompt_codex", account=account, prompt=prompt, **extra
        )

    async def subscribe_events(self) -> asyncio.Queue:
        """Return a queue that receives global lifecycle events.

        A single daemon subscription is shared; each caller gets their own
        unbounded queue and events are fanned out to all active subscribers.
        Call unsubscribe_events(q) to stop receiving events on a queue.
        """
        q: asyncio.Queue = asyncio.Queue()
        self._global_subs.add(q)
        if self._global_pump is None or self._global_pump.done():
            async def _pump():
                async for ev in self._client.subscribe("_global"):
                    for sq in list(self._global_subs):
                        sq.put_nowait(ev)
            self._global_pump = asyncio.create_task(_pump(), name="global-pump")
        return q

    async def unsubscribe_events(self, q: asyncio.Queue) -> None:
        """Remove q from the fan-out set; the shared pump continues for remaining subscribers."""
        self._global_subs.discard(q)

    def subscribe(self, session_id: str):
        return self._client.subscribe(session_id)

    @rpc_deadline
    async def display_bridge_ensure(self, sources: list[str], ssh_dests: dict[str, str],
                                    *, timeout: float | None = None) -> list[dict]:
        """Assert this (target) daemon's full set of bridged source hosts; returns each
        bridge's state (server/ipc/display_bridge_rpc.py)."""
        r = await self._client.call("display_bridge_ensure", sources=list(sources),
                                    sshDests=dict(ssh_dests), timeout=timeout)
        bridges = (r or {}).get("bridges") if isinstance(r, dict) else None
        return bridges if isinstance(bridges, list) else []

    async def x11_metrics(self) -> dict:
        return await self._client.call("x11_metrics")

    async def x11_open_browser(self, session_id: str, url: str | None = None) -> dict:
        return await self._client.call("x11_open_browser", session_id=session_id, url=url)

    # --- pm onboarding seams (phase 2, 2026-08-31) ---
    async def pm_onboarding_counts(self, project_id: str) -> "ProjectOnboardingView":
        """Build the onboarding engine's view for a project, via the daemon.

        The daemon returns a flat dict matching ``ProjectOnboardingView``'s fields;
        reconstruct the dataclass here so all callers (API routes, tests) receive the
        same type regardless of whether the orchestrator is in-process or remote."""
        from server.pm.onboarding import ProjectOnboardingView
        result = await self._client.call("pm_onboarding_counts", project_id=project_id)
        if result is None:
            # Daemon error: return a safe zero-state view rather than raising an
            # AttributeError later — consistent with other remote seams that return
            # empty collections on None (e.g. backlog_candidates, automation_statuses).
            return ProjectOnboardingView(
                state="registered",
                repo_count=0,
                backfill_done_count=0,
                feature_count=0,
                open_unclassified_count=0,
                pending_proposal_count=0,
            )
        return ProjectOnboardingView(**result)

    async def pm_onboard_spawn_map(self, slug: str, **kwargs) -> dict | None:
        """Spawn the archaeology map-synthesis session, via the daemon."""
        return await self._client.call("pm_onboard_spawn_map", slug=slug, **kwargs,
                                       timeout=SPAWN_RPC_TIMEOUT)

    async def pm_onboard_spawn_constitution(self, slug: str, **kwargs) -> dict | None:
        """Spawn the constitution-proposal session, via the daemon."""
        return await self._client.call("pm_onboard_spawn_constitution", slug=slug, **kwargs,
                                       timeout=SPAWN_RPC_TIMEOUT)

    async def pm_classify_run(self, slug: str, **kwargs) -> int:
        """Spawn one backlog-classification session, via the daemon."""
        r = await self._client.call("pm_classify_run", slug=slug, **kwargs,
                                    timeout=SPAWN_RPC_TIMEOUT)
        return int(r) if r is not None else 0

    async def certify_harvested_complete(self, session_id: str) -> None:
        """Certify a harvested one-shot session `complete` on the daemon that owns it
        (per-session routed by FleetOrchestrator)."""
        await self._client.call("certify_harvested_complete", session_id=session_id)

    async def pm_advance_map_merged(self, slug: str) -> None:
        """Advance map_proposed → map_merged, via the daemon."""
        await self._client.call("pm_advance_map_merged", slug=slug)

    async def pm_advance_live(self, slug: str) -> None:
        """Advance map_merged/classifying → live, via the daemon."""
        await self._client.call("pm_advance_live", slug=slug)

    async def sdlc_materialize_apply(self, proposal_id: str) -> dict:
        """Apply an accepted materialization proposal, via the daemon (#992).

        The daemon owns the gh credential ladder and the write journal, so the
        edge never makes these calls itself. A dead RPC is reported as a failed
        apply rather than raised: the route then answers 502 and still writes its
        audit row, and the proposal stays pending and resumable — exactly what it
        does for any other failure. ``outcome_unknown`` is surfaced verbatim
        because it changes what a human should do next: a timeout may mean the
        apply is still running on the daemon, so the journal (not this message) is
        the authority before retrying."""
        try:
            result = await self._client.call("sdlc_materialize_apply",
                                             proposal_id=proposal_id,
                                             timeout=MATERIALIZE_RPC_TIMEOUT)
        except DaemonUnavailable as exc:
            unknown = getattr(exc, "outcome_unknown", False)
            log.warning("sdlc_materialize_apply RPC unavailable (outcome_unknown=%s)",
                        unknown)
            return {"ok": False, "step": "rpc",
                    "error": f"session daemon unavailable: {exc}" + (
                        " — the apply may still be running there; check the "
                        "journal before retrying" if unknown else "")}
        if not isinstance(result, dict):
            return {"ok": False, "step": "rpc",
                    "error": "session daemon did not answer"}
        return result

    async def _pm_issue_rpc(self, method: str, **params) -> dict:
        """One human issue write over the daemon (its gh ladder, its journal). A dead
        RPC is data, not an exception: the write may still have landed there."""
        try:
            result = await self._client.call(method, **params, timeout=MATERIALIZE_RPC_TIMEOUT)
        except DaemonUnavailable:
            return {"ok": False, "step": "rpc", "error":
                    "Session daemon unavailable; the change may have completed. Reload before retrying"}
        if not isinstance(result, dict):
            return {"ok": False, "step": "rpc", "error": "Session daemon did not answer"}
        return result

    async def pm_issue_decision(self, work_item_id: str, decision: dict) -> dict:
        return await self._pm_issue_rpc("pm_issue_decision", work_item_id=work_item_id,
                                        decision=decision)

    async def pm_issue_close(self, work_item_id: str, close: dict) -> dict:
        return await self._pm_issue_rpc("pm_issue_close", work_item_id=work_item_id, close=close)

    async def pm_board_status(self, work_item_id: str, request: dict) -> dict:
        return await self._pm_issue_rpc("pm_board_status", work_item_id=work_item_id,
                                        request=request)

    async def pm_remove_dependency(self, work_item_id: str, blocker_ref: str) -> dict:
        """Delete one blocked-by edge, via the daemon (its gh ladder, its journal).
        A dead RPC is a failed removal, not an exception — the route answers 502
        and the row stays blocked, which is the truth."""
        try:
            result = await self._client.call("pm_remove_dependency",
                                             work_item_id=work_item_id,
                                             blocker_ref=blocker_ref,
                                             timeout=MATERIALIZE_RPC_TIMEOUT)
        except DaemonUnavailable as exc:
            log.warning("pm_remove_dependency RPC unavailable: %s", exc)
            return {"ok": False, "step": "rpc", "error": f"session daemon unavailable: {exc}"}
        if not isinstance(result, dict):
            return {"ok": False, "step": "rpc", "error": "session daemon did not answer"}
        return result

    async def pm_sync_wake(self) -> bool:
        """Wake the daemon's pm-sync loop so a sync-now request just committed on the
        edge runs now. Returns False when the daemon is unreachable: the stamp then waits
        for the loop's next scheduled tick, and the caller must say so rather than wait."""
        try:
            await self._client.call("pm_sync_wake")
        except DaemonUnavailable as exc:
            log.warning("pm_sync_wake RPC unavailable: %s", exc)
            return False
        return True

    def pm_map_changes(self):
        """Capability map-changes edits (roadmap spec §9) run EDGE-LOCAL, not over
        the daemon RPC: the service takes the API request's own DB session, and the
        edge already makes its own ``gh`` calls (repo/branch enumeration for the
        chooser). Same service class as in-process, on the same three injectable
        GitHub seams (runner, App-token provider, environment) so a test that
        swaps them is offline here too.

        The three pm-sync seams ``_resync_now`` needs are wired here too, so a
        retire/merge/triage-inline-create materializes into the ``Feature``
        table before the response returns on the edge exactly as it does on the
        daemon. Two of them (``list_feature_rows``/``apply_feature_plan``) are
        pure DB work and are the SAME module functions ``SessionOrchestrator``
        delegates to. The third differs by necessity: this process has no local
        clone, so it reads the capability docs over the GitHub API rather than
        with git plumbing — riding the same injected ``gh`` seams, so a test
        that swaps ``_gh_run`` is still offline."""
        from server.pm.feature_index import FeatureDocsRead
        from server.pm.feature_sync_seams import apply_feature_plan, list_feature_rows
        from server.pm.map_changes import MapChangesService, read_feature_docs_via_gh_api
        from server.pm.map_changes_gh import GhWrite

        def _gh_factory(repo: str) -> GhWrite:
            return GhWrite(repo, run=self._gh_run, app_token=self._gh_token_provider,
                           env=self._gh_env)

        async def _read_feature_docs(
            repo: str, ref: str | None = None,
        ) -> FeatureDocsRead:
            # Building the seam mints a GitHub App token (reads the PEM, takes
            # a process-global lock): blocking, so never on the loop.
            gh = await asyncio.to_thread(_gh_factory, repo)
            return await read_feature_docs_via_gh_api(gh, repo, ref)

        return MapChangesService(
            gh_factory=_gh_factory,
            read_feature_docs=_read_feature_docs,
            list_feature_rows=list_feature_rows,
            apply_feature_plan=apply_feature_plan,
        )

    async def aclose(self) -> None:
        if self._global_pump is not None and not self._global_pump.done():
            self._global_pump.cancel()
        self._global_subs.clear()
        await self._client.aclose()
