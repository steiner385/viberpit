from __future__ import annotations
import asyncio
import base64
import collections
import contextlib
import dataclasses
import functools
import hashlib
import inspect
import json
import logging
import os
import time
import uuid
from typing import AsyncIterator, Awaitable, Callable, Iterable
from claude_agent_sdk import (AssistantMessage, PermissionResultAllow, PermissionResultDeny,
                              ResultMessage, SystemMessage, TaskStartedMessage, TaskUpdatedMessage,
                              TaskNotificationMessage, TERMINAL_TASK_STATUSES)
from claude_agent_sdk._errors import CLIConnectionError, ProcessError
from viberpit import brand
from viberpit import copilot as _copilot_mod
from viberpit.accounts import provider_or_none as _provider_of
from server.aio import (bounded_wait, cancel_and_reap, format_task_dump, iter_exception_chain,
                        run_to_completion)
from server.assistant.context import PromptContext, render_context_header
from server.sessions.prompt_origin import PromptOrigin, render_origin_header
from server.hostname import self_host_name
from server.config import get_settings
from server.mcp_scope.resolve import McpToolRules
from server.mcp_health.status import (apply_auth_latch, observed_auth_failure, read_mcp_oauth,
                                      rejected_error, sanitize_statuses, server_for_tool,
                                      token_fingerprint)
from server.audit import redact_text as _redact_secret_shapes
from server.mcp_spec import is_mcp_tool
from server.obs.metrics import assistant_sessions_live, assistant_ttft_ms, assistant_turn_ms
from server.obs.context import bind_session, log_event
from .automation_execution import AutomationExecutionFence
from .background_tasks import _AGENT_TOOLS, _is_background_launch
from . import events as ev
from .rewind import (REWIND_BUSY, REWIND_CONTROL_TIMEOUT_S, REWIND_FAILED, REWIND_OUTCOME_UNKNOWN,
                     REWIND_UNAVAILABLE, RewindError, conversation_request, files_request,
                     map_cli_error)
from .driver_stream import _STREAM_DONE, DriverStream
from .flag_settings import (EFFORT_KEY, FAST_MODE_KEY, MCP_TOOLS_NOT_APPLIED,
                            MCP_TOOLS_UNAVAILABLE, OUTPUT_STYLE_KEY, PERMISSIONS_KEY,
                            SETTINGS_CONTROL_TIMEOUT_S, SETTINGS_FAILED,
                            SETTINGS_INVALID, SETTINGS_REFUSED, SETTINGS_UNAVAILABLE,
                            SettingsError, compose_permissions, effort_levels, live_fast_mode,
                            live_output_style, model_options, output_styles)
from .memory_files import normalize_memory_files
from . import sandbox as sandbox_mod
from .plugin_reload import (RELOAD_BUSY, RELOAD_CONTROL_TIMEOUT_S, RELOAD_FAILED, RELOAD_REFUSED,
                            RELOAD_UNAVAILABLE, ReloadError)
from .plugin_reload import outcome as reload_outcome
from .plugin_reload import request as reload_request
from .failure import classify, TurnFailure
from .engine import (EFFORT_UNCHANGED, AgentCapabilities, AgentDriverConfig,
                     AgentDriverFactory, AgentEngine, _EffortUnchanged,
                     flag_settings_enabled)
from .translator import Translator
from .permissions import PermissionRegistry, to_sdk_permission_mode
from .orphaned_asks import (AUTOPILOT_ANSWER_PREFIX, CLOSE_REASON_RESTART,
                            QUESTION_MODE_AUTOPILOT,
                            QUESTION_MODE_INTERRUPTED,
                            RESTART_ASK_MESSAGE)
from .questions import QuestionRegistry
from . import answered_elsewhere
from .sdk_contract import is_turn_message
from .status import SEEDABLE_STATUSES, StatusSignals, derive_status
from .session_env_repair import repair_session_env
from .transcript_repair import (INTERRUPT_TEXT, RESTART_INTERRUPT_TEXT, find_transcript,
                                repair_transcript)
from .types import ASSISTANT_KIND, is_assistant_kind

_IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})

# A typed answer to an AskUserQuestion card ("Write a response" / "Chat about
# this") is often a question or pushback, not a choice. Read as "an answer", the
# model once replied only in its thinking — collapsed in the UI — and re-asked
# "Given that, …", leaving the user to guess what "that" was (session 912f7ba5).
_TYPED_ANSWER_MODES = frozenset({"freeform", "chat"})
TYPED_REPLY_NOTE = (
    "(The user typed this rather than picking an option. If it asks a question or "
    "pushes back, answer it in a visible reply before asking anything else — the user "
    "cannot see your thinking, so never refer back to reasoning you did not write out.)"
)

log = logging.getLogger(__name__)

# DIAGNOSTIC (temporary): gate the per-emit status trace. Off by default — set
# VIBERPIT_STATUS_TRACE=1 to capture the raw derived status + its input signals
# when chasing false-"Ready" reports. Remove with the trace itself once settled.
_STATUS_TRACE = os.environ.get("VIBERPIT_STATUS_TRACE", "false").lower() in ("1", "true", "yes", "on")

# Events that reconstruct a turn's transcript — the only ones retained in the
# in-progress-turn buffer and replayed to a late subscriber. Control/ephemeral
# events (Status, QueueUpdate, ContextUsage, Suggestions, Title, PermissionRequest,
# Question, Condensing, TurnFailure) are re-emitted from authoritative state by the
# WS attach path (_emit_live_extras); buffering them would double-emit.
_TURN_CONTENT = (ev.UserMessage, ev.TurnStart, ev.TurnModel, ev.SessionMeta,
                 ev.TextDelta, ev.ThinkingDelta, ev.ToolCall, ev.ToolResult,
                 ev.TurnAnchor, ev.UserPromptUuid, ev.TurnEnd, ev.ErrorEvent,
                 # The turn's asks and their resolutions ride the attach snapshot too, so
                 # a mid-turn reattach re-delivers a pending permission/question AT ITS
                 # PLACE in the turn — after the prompt and the content that led to it —
                 # exactly as the daemon ring does in remote mode. The WS bridge used to
                 # re-emit pending asks separately, AHEAD of the open-turn resupply; the
                 # client fabricated the assistant turn for that early copy and the
                 # re-supplied prompt then landed under it (the "prompt stuck at the
                 # bottom" bug). The resolutions must travel with them so an already-
                 # decided ask does not resurrect as pending on the reattached view.
                 ev.PermissionRequest, ev.PermissionResolved, ev.Question, ev.QuestionResolved)

# How long aclose() waits for the CLI to flush its synthetic interrupt result for a
# turn wedged mid-tool-call before giving up and cancelling the drain.
_CLOSE_GRACE_SEC = 5.0
# MCP status settle loop: servers are `pending` at connect and settle within ~15 s.
MCP_SETTLE_INTERVAL_S = 5.0
MCP_SETTLE_MAX_S = 30.0

# Budget for the SDK client's __aexit__ during aclose(): the real client runs two
# 5s subprocess-terminate timeouts internally, so 15s covers it with headroom while
# still keeping a wedged exit from hanging teardown (#846).
_CLOSE_AEXIT_TIMEOUT_S = 15.0

# How long aclose() waits for the CLI to PERSIST the turn's last assistant message
# before terminating it (#1012). The CLI writes its transcript lazily, and __aexit__
# goes straight to terminate-then-kill — so a completion teardown (which fires in the
# same tick as the turn's ResultMessage) could kill the subprocess with its final
# reply still in the buffer, exactly as #1009 lost a real answer. Costs nothing in
# the ordinary case: the entry is normally already on disk, so the first scan
# returns and the wait is one stat. Only a genuinely unflushed reply pays, which is
# the case worth paying for.
_TRANSCRIPT_FLUSH_GRACE_S = 5.0
#: Ceiling on each pre-start repair step of a resume (transcript lookup, session-env
#: scrub). The repair is best-effort; the 90s driver-start budget is not (#3575).
_RESUME_REPAIR_BUDGET_S = 15.0
_TRANSCRIPT_FLUSH_POLL_S = 0.1

# What a clean-but-slow aclose() can legitimately take: the sum of its SEQUENTIAL
# stage bounds — interrupt, pump wait, pump reap, source pending + cursor close
# (each `_CLOSE_GRACE_SEC`), the transcript flush, then the SDK __aexit__. Derived,
# never restated, so the orchestrator's wait for a completion release cannot drift
# below the release it waits for again (#2655: a hand-tuned 20 s did, every time).
ACLOSE_BUDGET_S = 5 * _CLOSE_GRACE_SEC + _TRANSCRIPT_FLUSH_GRACE_S + _CLOSE_AEXIT_TIMEOUT_S
# Bytes of transcript tail scanned for the uuid. The entry we are waiting for is the
# last (or near-last) line by construction; an entry bigger than this window simply
# times out into the pre-#1012 behaviour rather than reading a multi-MB file 50x.
_TRANSCRIPT_TAIL_BYTES = 1 << 20


def _scan_transcript_tail(path: str, needle: str, *, last_size: int) -> tuple[bool, int]:
    """``(is *needle* in the file's tail, the file's current size)``.

    Skips the read entirely when the file has not grown since ``last_size`` — a poll
    loop over a transcript that nothing is appending to must not re-read a megabyte
    every tick. Never raises: an unreadable/absent transcript is simply "not yet".
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return False, last_size
    if size == last_size:
        return False, size
    try:
        with open(path, "rb") as fh:
            if size > _TRANSCRIPT_TAIL_BYTES:
                fh.seek(size - _TRANSCRIPT_TAIL_BYTES)
            return needle.encode() in fh.read(), size
    except OSError:
        return False, size


async def wait_for_transcript_entry(path: str, uuid: str, *, grace: float) -> bool:
    """Whether *uuid* reaches the tail of the transcript at *path* within *grace*
    seconds — the CLI writes each entry under its message uuid, so this waits on the
    fact rather than a guessed interval. Polls ``_scan_transcript_tail`` off the loop
    (a file that has not grown is not re-read). Never raises; the caller logs."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + grace
    size = -1
    while True:
        found, size = await asyncio.to_thread(_scan_transcript_tail, path, uuid,
                                              last_size=size)
        if found:
            return True
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(_TRANSCRIPT_FLUSH_POLL_S)

# Soft notice text surfaced when a dropped turn is being auto-resent.
_RECOVERING_MSG = "Recovering the dropped turn…"
# auth_stale: the CLI answered "Not logged in" from a stale in-memory token. The
# orchestrator relaunches it on the current credentials and re-sends the prompt.
_RECOVERING_AUTH_MSG = ("Claude Code lost its login — restarting the session with "
                        "fresh credentials and re-sending your message…")
_SOFT_RECOVERY_MSGS = {"turn_dropped": _RECOVERING_MSG, "auth_stale": _RECOVERING_AUTH_MSG}

# Prefix on the deny message a prompt sends to a permission it unparks (see
# send_prompt). It has to say two things the model would otherwise get wrong: the tool
# did NOT run, and what follows is the user steering rather than a refusal to engage.
# The bare "denied by user" it replaces reads as "stop", which is what made the model
# re-attempt the same blocked writes instead of following the instruction (#1504).
PROMPT_STEER_DENY_PREFIX = (
    "[This tool use was NOT run. The user sent a message instead of answering the "
    "approval prompt — their message follows. Follow it; re-request this tool only if "
    "it is still needed.]"
)

# Prefix on the deny reason a card deny WITH a comment hands the model (the plan card's
# "Keep planning" guidance, a Desktop-style deny message; PermissionRegistry.resolve
# records it). Same reasoning as PROMPT_STEER_DENY_PREFIX: a bare comment as the deny
# reason reads as "stop", so it has to say the user is steering, not ending the turn.
USER_DENY_COMMENT_PREFIX = (
    "[The user declined this and said the following. Follow their guidance and "
    "continue — for a plan, keep planning and revise it.]"
)

# Lead-in on the user prompt that carries a deny comment on an engine whose approval
# protocol has no text field (Codex; SessionOrchestrator.resolve_permission). It is
# the operator's own message, so it stays short and in the first person.
DENY_COMMENT_PROMPT_PREFIX = "Re the request I just declined: "


async def _aiter_one(message: dict):
    yield message


# Sentinel returned by _MessageSource.next() once the SDK stream has ended (the
# subprocess is gone). A value rather than an exception so the two consumers (a
# prompt's drain, the idle listener) branch on it the same way as on a message.
_EOF = object()


# Detached reapers for a cursor whose in-flight ``__anext__`` outlived its own
# cancellation. Holding the task (and through it the generator) is the point — see
# ``_close_cursor_when_idle``.
_ORPHAN_CURSOR_CLOSERS: set[asyncio.Task] = set()


def _close_cursor_when_idle(gen, pending: asyncio.Future, phase: str) -> None:
    """Close an abandoned cursor OURSELVES, once its frame is free again.

    ``bounded_wait`` gave up on the in-flight ``__anext__``, so the generator is
    still running: ``aclose()`` now would raise ``aclose(): asynchronous generator
    is already running`` (#1870). Dropping the reference instead is worse — the
    generator then falls to asyncio's asyncgen finalizer hook, which closes it in a
    task NOBODY holds, and a close that raises (the SDK's transport re-raises a
    non-zero CLI exit from its own ``finally``, #1869) surfaces as an unattributed
    "Task exception was never retrieved". So: hold it, wait for the frame, close it,
    and retrieve the outcome here.

    The wait is deliberately unbounded — this task's whole job is to outlive the
    teardown that gave up, and it costs one parked coroutine. Loop shutdown cancels
    it like any other task (nothing here swallows a cancellation, #1164).
    """
    async def _reap() -> None:
        try:
            await asyncio.wait({pending})
            await gen.aclose()
        except Exception:  # noqa: BLE001 - a retired cursor's close cannot affect anything live
            log.debug("cursor close failed after abandonment phase=%s", phase, exc_info=True)

    task = asyncio.ensure_future(_reap())
    _ORPHAN_CURSOR_CLOSERS.add(task)
    task.add_done_callback(_ORPHAN_CURSOR_CLOSERS.discard)


#: Raw keys of a CLI ``user`` stream message that the SDK's parser drops but the
#: translator needs: ``isSynthetic`` marks the CLI's own meta prompt on a
#: ``--replay-user-messages`` echo (claude 2.1.331).
_CLI_USER_FLAGS = ("isSynthetic", "isMeta", "isReplay", "origin")


def parse_cli_message(data):
    """One raw CLI stream-json message as the SDK's typed message, or None for a type
    the SDK skips. A ``UserMessage`` also carries ``cli_flags`` (the ``_CLI_USER_FLAGS``
    keys the SDK's parser drops). The one parse used by the live driver and by the
    remote sessions watcher, which reads the same stream-json from claude.ai.
    Raises the SDK's ``MessageParseError`` on a malformed message."""
    from claude_agent_sdk import UserMessage
    from claude_agent_sdk._internal.message_parser import parse_message
    message = parse_message(data)
    if isinstance(message, UserMessage) and isinstance(data, dict):
        flags = {k: data[k] for k in _CLI_USER_FLAGS if k in data}
        if flags:
            message.cli_flags = flags  # type: ignore[attr-defined]
    return message


def _with_cli_flags(client):
    """``client.receive_messages()``, with each ``UserMessage`` also carrying
    ``cli_flags`` — the raw ``_CLI_USER_FLAGS`` keys the SDK's ``parse_message`` drops.

    Mirrors the SDK client's own loop (``async for data in query.receive_messages():
    parse_message(data)``) over the same single raw stream. Only for the real SDK
    client; anything else (test fakes) is iterated as is."""
    from claude_agent_sdk import ClaudeSDKClient
    query = getattr(client, "_query", None)
    raw = getattr(query, "receive_messages", None)
    if not isinstance(client, ClaudeSDKClient) or raw is None:
        return client.receive_messages()

    async def _gen():
        async for data in raw():
            message = parse_cli_message(data)
            if message is None:
                continue
            yield message
    return _gen()


class _MessageSource:
    """The ONE cursor over ``client.receive_messages()``, shared by a prompt's drain and
    the idle listener, and safe to hand over between them by cancellation.

    The SDK's stream is a single bounded channel; whoever awaits it must be exactly one
    consumer at a time, and the hand-off (idle listener cancelled → drain takes over)
    must not lose the message that was in flight at that instant. anyio's memory-stream
    ``receive()`` CAN drop an item delivered in the same tick as the cancellation (the
    sender hands it to the parked receiver, whose wake-up then raises CancelledError).
    So the in-flight ``__anext__`` is never cancelled with its awaiter: it runs as its
    own future, the awaiter waits on a shield, and a cancelled awaiter leaves the
    future in place for the next caller to collect.
    """

    def __init__(self, client) -> None:
        self._gen = _with_cli_flags(client)
        self._pending: asyncio.Future | None = None

    async def next(self):
        """The next SDK message, or ``_EOF`` once the stream has ended."""
        if self._gen is None:
            # A retired cursor IS at EOF: aclose() drops the generator so nothing
            # can revive it, and both consumers already branch on _EOF.
            return _EOF
        if self._pending is None:
            self._pending = asyncio.ensure_future(self._gen.__anext__())
        pending = self._pending
        try:
            msg = await asyncio.shield(pending)
        except asyncio.CancelledError:
            # Only this awaiter was cancelled: `pending` keeps running and stays
            # stored, so its message is delivered to the next next() — never lost.
            raise
        except StopAsyncIteration:
            self._pending = None
            return _EOF
        except BaseException:
            self._pending = None
            raise
        self._pending = None
        return msg

    async def aclose(self, grace: float, *, phase: str) -> None:
        """Retire the cursor. Bounded like every other teardown wait: a cancel-immune
        ``__anext__`` (a stream that swallows the cancel, #846) is abandoned after
        ``grace`` rather than wedging the close.

        The close itself is OWNED, never dropped and never blanket-suppressed.
        ``suppress(BaseException)`` around an await in a teardown path swallows the
        CALLER'S cancellation as readily as the generator's failure (#1164), and a
        generator left unclosed is finalized by asyncio's GC hook in an unowned task
        whose failure nobody retrieves (#1869, #1870). ``bounded_wait`` does both
        jobs: it absorbs only the child's cancellation and it retrieves the outcome.
        """
        pending, self._pending = self._pending, None
        gen, self._gen = self._gen, None
        if gen is None:
            return
        if pending is not None and not pending.done():
            pending.cancel()
            await bounded_wait(pending, timeout=grace, phase=phase, cancel_grace=grace)
            # `pending.done()`, not bounded_wait's return: it answers False for a
            # clean-but-slow cancellation too, and that generator IS free to close.
            # Only an ABANDONED __anext__ still owns the frame.
            if not pending.done():
                _close_cursor_when_idle(gen, pending, phase)
                return
        closing = asyncio.ensure_future(gen.aclose())
        await bounded_wait(closing, timeout=grace, phase=f"{phase}:cursor-close",
                           cancel_grace=grace)


# How much of the CLI's stderr a failed start carries (#3636): enough for the CLI's own
# reason ("Not logged in", an expired token), never a whole debug dump.
_STDERR_EXCERPT_LINES = 20
_STDERR_EXCERPT_CHARS = 2000


class ClaudeCliExited(ProcessError):
    """The Claude CLI exited while the driver was starting it (#3636).

    The SDK's ``ProcessError`` from ``initialize`` says only "Check stderr output for
    details"; this one carries the CLI's stderr tail, bounded and with credential-shaped
    values removed (``stderr_excerpt``). A subclass, so every ``ProcessError`` check
    still holds."""

    def __init__(self, exit_code: int | None, stderr_excerpt: str):
        self.stderr_excerpt = stderr_excerpt
        super().__init__("Claude CLI exited during start", exit_code=exit_code,
                         stderr=stderr_excerpt or "(no stderr captured)")


def _accepts_kwarg(fn: Callable, name: str) -> bool:
    """True when *fn* takes keyword *name* (named or through ``**kwargs``)."""
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == name or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


def _is_control_error_reply(exc: BaseException) -> bool:
    """True when the SDK raised a control ``error`` REPLY from the CLI.

    claude-agent-sdk 0.2.105 (``_internal/query.py``) raises a reply as a bare
    ``Exception(error_text)``; a timeout is a bare ``Exception`` raised ``from``
    ``TimeoutError``; a dead transport is ``CLIConnectionError`` or the reader's own
    exception type."""
    return type(exc) is Exception and not isinstance(exc.__cause__, TimeoutError)


class ClaudeAgentDriver:
    """Drives one Claude session via an SDK client, exposing normalized events.

    The orchestrator composes the per-account config dir and passes it as `config_dir`;
    `sdk_factory(cwd, config_dir, can_use_tool, mode, resume) -> SDKClientProtocol | Awaitable[SDKClientProtocol]` builds
    the client (production = real ClaudeSDKClient; tests = FakeSDKClient).
    """

    engine = AgentEngine.CLAUDE_CODE
    capabilities = AgentCapabilities(
        models=True,
        interrupt=True,
        approvals=True,
        questions=True,
        adopt=True,
        self_model_switch=True,
        subagents=True,
        attachments=True,
        account_rotation=True,
        # The CLI enumerates its own built-ins, custom commands and skills
        # through `get_server_info()`, and parses `/name` itself when a turn
        # starts — so text passthrough IS this engine's native dispatch and
        # `vendor_skills` stays False.
        vendor_commands=True,
        mcp_status=True,
        # A resume carries the SDK client's full `system_prompt` append (the
        # marker/tool instructions) and `mcp_servers` overlay again — unlike
        # Codex's `thread/resume`, nothing declared at session start is lost.
        durable_tool_surface=True,
        # The Library surface scans/mutates CLAUDE_CONFIG_DIR directly
        # (server/library/scan.py, mutate.py) — Claude's shared config
        # directory, not a per-session concept.
        library_management=True,
        # Fork from here (D-8): `--resume <sid> --fork-session --resume-session-at
        # <uuid>`, verified on CLI 2.1.316. The flag is hidden, so the capability is
        # also gated by VIBERPIT_FORK_ENABLED (engine.fork_supported).
        fork=True,
        # Rewind to here (D-9): CLI file checkpoints + the `rewind_files` /
        # `rewind_conversation` control requests, verified on CLI 2.1.317. Internal
        # surfaces, so also gated by VIBERPIT_REWIND_ENABLED (engine.rewind_supported).
        rewind=True,
        # Live flag settings (D-14): `apply_flag_settings` on the control channel —
        # fast mode and a live effort change — verified on CLI 2.1.318.
        flag_settings=True,
        # Move to host (D-17): the transcript lives on the shared ~/.claude tree and
        # `--resume <id>` loads it from any cwd — verified on CLI 2.1.293 and 2.1.318.
        # Also gated by VIBERPIT_SESSION_MOVE_ENABLED (engine.move_supported).
        cross_host_transfer=True,
        # Sandbox (D-23): the CLI's own sandbox through the spawn's `--settings` JSON,
        # verified with the internal `get_sandbox_dialog` control request — verified on
        # CLI 2.1.293 and 2.1.319. Also gated by VIBERPIT_SANDBOX_ENABLED
        # (sandbox.sandbox_supported).
        sandbox=True,
    )

    def __init__(self, session_id, account, cwd, config_dir, *, mode, sdk_factory, registry,
                 identity, denylist=PermissionRegistry.DANGEROUS, resume=None,
                 on_session_id=None, on_sync_back: Callable[[], None] | None = None,
                 on_status=None, on_record_condense_ms=None, get_condense_estimate=None,
                 on_recoverable_failure=None, on_context_usage=None, on_memory_files=None,
                 on_model_options=None, on_fast_mode_state=None, on_output_styles=None,
                 on_mcp_status=None, clock=None, suggester=None,
                 desired_disabled_mcp: list[str] | None = None, assistant_api=None, on_sub_agents_changed=None, on_background_work_changed=None,
                 on_turn_anchor: Callable[[str, str, str], None] | None = None,
                 on_prompt_uuid: Callable[[str, str, str], None] | None = None,
                 before_execution=None,
                 automation_execution_id=None, after_execution_close=None,
                 resumed_after_restart: bool = False,
                 fork_resume_at: str | None = None,
                 load_mcp_tool_rules=None,
                 sandbox: bool = False,
                 on_sandbox_state=None):
        self.automation_execution_id = automation_execution_id
        self._automation_fence = AutomationExecutionFence(before_execution, after_execution_close)
        self._automation_tasks: set[str] = set()
        self._automation_task_tools: dict[str, str] = {}
        self._automation_background_tools: set[str] = set()
        self._automation_observation_complete = resume is None
        self._automation_terminal_observed = False
        self._automation_close_ok = False
        self._automation_predecessor_unknown = False
        self.session_id = session_id
        self.account = account
        self.cwd = cwd
        self.config_dir = config_dir
        self.mode = mode
        # The permission mode active immediately before plan mode was entered, so
        # exiting plan restores it instead of collapsing to the SDK 'default' engine.
        self._pre_plan_mode: str | None = None
        # Backing field for the ``identity`` property — the registries it cascades
        # to are not built yet at this point, so the ctor writes it directly.
        self._identity = identity
        self.denylist = denylist
        self.resume = resume
        # Resuming a turn a daemon restart cut off (#2922): the transcript repair at
        # start() then blames the restart, not the user.
        self._resumed_after_restart = resumed_after_restart
        # Fork from here (D-8): `resume` is then the SOURCE session's id, resumed as a
        # new forked session cut at this transcript uuid. See start().
        self._fork_resume_at = fork_resume_at
        self._engine_session_id: str | None = None
        self._on_session_id = on_session_id
        self._on_sync_back = on_sync_back
        # async callback ``on_status(session_id, derived_status)`` — keeps
        # SessionRecord.status (shown in the session LIST) in sync with the driver's
        # real state, using the RICH derived vocabulary (in_progress / waiting_input /
        # ready_review / done / idle), not just the live working/idle of the StatusBar.
        self._on_status = on_status
        self._on_record_condense_ms = on_record_condense_ms
        self._get_condense_estimate = get_condense_estimate
        self._condense_started_at: float | None = None
        # async callback ``on_recoverable_failure(session_id, kind, retry_after)`` fired
        # when a turn fails with a recoverable kind (rate_limit / auth_401 / process_crash). The
        # orchestrator drives the actual recovery (same-account retry/recompose, then
        # rotation). ``clock`` is injected only for deterministic retry-after-from-reset
        # tests; production uses wall-clock time.
        self._on_recoverable_failure = on_recoverable_failure
        # async callback ``on_context_usage(session_id, used_tokens, max_tokens)`` fired
        # after each turn settles. Lets the orchestrator persist the exact reading on the
        # SessionRecord so the WS bridge can replay it on attach (the live ContextUsage event
        # is otherwise never re-emitted, leaving reloaded sessions on the 0%-pinning fallback).
        self._on_context_usage = on_context_usage
        # async callback ``on_memory_files(session_id, files)`` (D-13): the CLI's loaded
        # memory set from the same reading, persisted so attach re-emits it and the
        # owning-host viewer can allow exactly those paths.
        self._on_memory_files = on_memory_files
        # async callback ``on_model_options(session_id, rows)`` (D-14): the CLI's
        # ``initialize`` model list, reported once per CLI start. True back = the stored
        # fast mode was dropped, so this CLI (started with it) is told to turn it off.
        self._on_model_options = on_model_options
        # async callback ``on_fast_mode_state(session_id, state, reason)``: the CLI's live
        # fast-mode state, from ``initialize`` and each ``system/init`` (the SDK's typed
        # ``ResultMessage`` drops the copy the CLI also puts on ``result`` frames).
        self._on_fast_mode_state = on_fast_mode_state
        # async callback ``on_output_styles(session_id, styles, current)`` (D-16a): the
        # CLI's ``initialize`` style list and its starting style, once per CLI start.
        self._on_output_styles = on_output_styles
        # Serializes ``apply_flag_settings``: each reply is awaited before the next write
        # goes out, since back-to-back writes read stale values (D-14 spike §1.3).
        self._flag_settings_lock = asyncio.Lock()
        # Serializes ``push_oauth_token``: one environment update in flight at a time.
        self._env_push_lock = asyncio.Lock()
        # Sandbox (D-23): this driver's spawn carries the sandbox block and start() does
        # not return until the CLI proves it is running (`_enter_sandboxed`).
        self._sandbox = bool(sandbox)
        self._on_sandbox_state = on_sandbox_state
        # The CLI's stderr, every spawn (#3636): where its own refusal text lands when
        # the spawn fails — the sandbox's, and an exit 1 at `initialize` (the SDK's
        # ProcessError only ever says "Check stderr output for details").
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=200)
        self._sandbox_tmp: sandbox_mod.SessionTmp | None = None
        # The in-flight registry a sandboxed CLI's hooks share (owner decision
        # 2026-11-07): writes are serialised against running Bash in every thread.
        self._sandbox_gate: sandbox_mod.SandboxGate | None = (
            sandbox_mod.SandboxGate(alive=lambda: self._client is not None
                                    and not self._stream_ended)
            if self._sandbox else None)
        self._on_mcp_status = on_mcp_status
        self._mcp_last: list = []                     # last snapshot, auth latch applied
        self._mcp_base: list = []                     # last sanitized snapshot, before the latch
        # Observed auth failures (spec 2026-10-13): server -> (error, token fingerprint). The
        # fingerprint is a hash of the token the server rejected, so a re-auth clears it.
        self._mcp_auth_latch: dict[str, tuple[str, str]] = {}
        self._mcp_tool_calls: dict[str, str] = {}     # in-flight MCP tool_id -> tool name
        # Servers the orchestrator wrote to the CLI's disabledMcpServers; re-applied once per
        # CLI start because a racing compose() can erase that list before the CLI reads it.
        self._desired_disabled_mcp = desired_disabled_mcp
        self._mcp_enforced = False
        # Per-tool MCP rules (D-16b): ``load_mcp_tool_rules(session_id)`` reads the
        # persisted ones at every CLI start; the composed denies are sent through the flag
        # layer before the first prompt.
        self._load_mcp_tool_rules = load_mcp_tool_rules
        # Applied (the CLI accepted them) vs desired (what the next compose starts from;
        # differs only after a failed start apply). Both change under _mcp_tool_lock only.
        self._mcp_tool_rules: McpToolRules | None = None
        self._mcp_tool_desired: McpToolRules | None = None
        self._mcp_tools_enforced = True
        # True after the start-time rules read failed twice: the desired rules are an empty
        # stand-in, so a live toggle re-reads them before composing (fail closed).
        self._mcp_tool_rules_unread = False
        self._mcp_tool_lock = asyncio.Lock()
        self._mcp_unsupported = False                 # latched after the first control-request failure
        self._mcp_poll_task: asyncio.Task | None = None
        # Fired (synchronously, with the session id) when a Task sub-agent starts or
        # ends, so the orchestrator can refresh the persisted per-session sub-agent
        # summary the board's cards read. Without it the summary only refreshes on a
        # status change, and a card stays "no agents" for a whole turn that spawned
        # four (seen 2026-09-12: header chip said 4 agents, card showed none).
        self._on_sub_agents_changed = on_sub_agents_changed
        self._on_background_work_changed = on_background_work_changed
        # Fired (synchronously) with (session id, turn id, transcript uuid) for each
        # TurnAnchor (D-8), so the orchestrator keeps SessionRecord.turn_anchors live.
        self._on_turn_anchor = on_turn_anchor
        # Fired (synchronously) with (session id, user turn id, CLI prompt uuid) for each
        # UserPromptUuid (D-9), so the orchestrator keeps SessionRecord.prompt_uuids live.
        self._on_prompt_uuid = on_prompt_uuid
        self._clock = clock or time.time
        self._last_progress_at: float = self._clock()
        self._last_rate_reset: int | None = None  # resets_at (epoch s) from a RateLimitEvent
        self._last_rate_limit_type: str | None = None  # rate_limit_type from a RateLimitEvent
        self._factory = sdk_factory
        # The loopback HTTP client an assistant-kind session's MCP tools call
        # ViberPit's own API through (server/assistant/client.py). None for every
        # coding session. Owned here (not the orchestrator) so it is closed exactly
        # once, alongside the SDK client, in aclose() below.
        self._assistant_api = assistant_api
        if self._assistant_api is not None:
            assistant_sessions_live.inc()
        self._reg = registry
        self._qreg = QuestionRegistry()
        self._tr = Translator()
        self._client = None
        # The title last given to this CLI's Remote Control bridge (push_bridge_title);
        # None until one lands. Cleared whenever the bridge may be a new one.
        self._bridge_title_sent: str | None = None
        # The last `<ccswitch-context …/>` header actually SENT to the SDK (assistant
        # sessions only) — the header is re-sent only when it changes, not on every
        # prompt. Deduped on the rendered STRING rather than the context dict so "did
        # the header change" is exact (it also covers the host attribute), and only
        # ever advanced in _start_turn at the moment the header goes out: a prompt
        # that is queued and then abandoned by a Stop never announced its route, so
        # it must not suppress the header for the next prompt on that route.
        self._last_context_header: str | None = None
        # Broadcast fan-out: each events() subscriber gets its own queue. A single
        # asyncio.Queue is a WORK queue (each item to one getter) — fatal when
        # "attach" happens more than once per session (reconnect, 2nd viewer).
        self._subscribers: set[asyncio.Queue] = set()
        # Coalesced transcript events of the IN-PROGRESS turn, replayed to a late
        # subscriber so a mid-stream (re)attach shows the whole message, not the tail.
        self._turn_buffer: list = []
        self._pump: asyncio.Task | None = None
        # True from the moment a `_start_turn` claims the cursor until its pump exists.
        # Distinct from `_turn_active`, which `_end_turn` deliberately leaves set across
        # its own dequeue into `_start_turn` (PR #1480) and so cannot gate that call.
        self._starting_turn: bool = False
        # D-9: set while a rewind sequence owns the idle client (`rewind_hold`).
        self._rewind_held: bool = False
        self._titled: bool = False
        # Each entry: (text, images, context). The context chip (assistant sessions
        # only, spec §4.5) rides along so a prompt that waits in the queue still gets
        # its header and its transcript chip when it finally starts — rendering
        # happens at DEQUEUE time in _start_turn, never here.
        self._queue: list[tuple[str, list[dict], PromptContext | None, PromptOrigin | None]] = []
        # Live Task sub-agents: spawning tool-use id -> CLI task id, from the translator's
        # SubAgentStarted/Ended events. Powers stop_subagent (stop_task needs the task id)
        # and permission attribution (a sub-agent's can_use_tool ctx.agent_id IS its task
        # id — verified against claude 2.1.268, spec §2).
        self._subagent_tasks: dict[str, str] = {}
        self._turn_active: bool = False
        # Epoch seconds of the in-progress turn's start; None whenever no turn is
        # active. Consumed by the WS attach path (→ replay_window.turn_started_at)
        # to scope the incomplete-turn drop to the turn that actually is in progress.
        self._turn_started_at: float | None = None
        # Epoch seconds of the in-progress turn's first TextDelta, or None until one
        # arrives (reset per-turn in _start_turn / _open_autonomous_turn). Assistant-kind
        # only — feeds assistant_ttft_ms (spec §4.10).
        self._turn_first_delta_at: float | None = None
        # The SDK cursor hit EOF (or raised) with nobody closing this driver: the CLI
        # exited, or — the 2026-09-16 shape — its stdout reader died on an oversized
        # line while the process lived on. Once set, nothing will ever be READ from
        # this client again (no events, no results, no permission asks), so no
        # control request may be issued against it and no prompt written to it; the
        # orchestrator is recomposing the driver. See _on_stream_ended.
        self._stream_ended: bool = False
        # One recovery per driver for the crash class (process_crash / stream_lost):
        # the drain's classified error and the EOF that always follows it must not
        # each recompose the session.
        self._crash_signalled: bool = False
        self._retrying: bool = False
        self._condensing: bool = False
        self._turns_completed: int = 0
        self._last_turn_outcome: str = "success"
        # (base, effective) pair from the last on_status overlay (or seed_status):
        # current_status() reports `effective` while the raw derivation still equals
        # `base`, keeping the attach snapshot in step with the session list.
        self._status_overlay: tuple[str, str] | None = None
        self._last_pr_resolution: str | None = None
        self._last_pr_resolution_source: str | None = None
        self._last_pr_resolution_note: str | None = None
        self._last_model_request: dict | None = None
        # Per-turn, NOT sticky like _last_pr_resolution: the reason belongs to the turn
        # that handed back, and the next turn clears it so the orchestrator can never
        # audit a stale reason against a later waiting_question.
        self._last_hand_back_reason: str | None = None
        # The ask of a `hand_back` call read MID-TURN (#2647): set from
        # ev.HandBackRequested the moment the Translator sees the tool-use block, read
        # by `_persist_status` beside a busy status, and handed over to
        # `_last_hand_back_reason` by the TurnEnd that latches it. Cleared at turn
        # start and by `_reset_turn_flags` (interrupt) so it never outlives its turn.
        self._pending_hand_back_reason: str | None = None
        self._suggester = suggester
        self._suggest_task: asyncio.Task | None = None
        self._last_user_text: str = ""
        self._turn_produced_output: bool = False
        self._last_assistant_parts: list[str] = []
        self._last_turn_id: str = ""
        # The CLI's own uuid for the last TOP-LEVEL assistant message it streamed —
        # the same uuid it writes into the transcript entry for that message, which
        # is what makes "has the CLI persisted its reply yet?" an observable question
        # at teardown (#1012). Sub-agent messages are excluded: a Task's reply is not
        # the turn's answer, and its sidechain entry is not what a resume reads back.
        # Cleared once observed on disk, so a teardown never waits for a turn whose
        # flush it already witnessed.
        self._last_assistant_uuid: str | None = None
        self._last_suggestions: list[str] = []
        # Signature (sha1 of the last generated context) guarding _run_suggestions
        # against regenerating byte-identical suggestions across turn boundaries.
        self._last_suggest_sig: str | None = None
        self._idle_seeded: bool = False
        # The single cursor over the SDK stream (see _MessageSource) and the task that
        # drains it BETWEEN prompts. The CLI emits whole turns with no query() behind
        # them (a background task's <task-notification> it injects as a user message),
        # and the SDK channel is bounded — an unread stream blocks the CLI on stdout and
        # replays the stale turn into the next prompt (incident 2026-09-03: a stale
        # `complete` result released the driver mid-answer). So the stream is consumed
        # at ALL times: by the prompt's pump while a prompt turn runs, else by the
        # listener, which tracks a CLI-initiated turn exactly like a prompt's.
        self._source: _MessageSource | None = None
        self._listener: asyncio.Task | None = None
        self._closing: bool = False
        # Asks the CLI settled because they were answered in the Claude app (Remote
        # Control), keyed by the asking tool_use id: the outcome is read off that call's
        # tool_result when it streams in (see _settle_answered_elsewhere).
        self._answered_elsewhere: dict[str, dict] = {}
        # Status refreshes scheduled from a cancelled ``can_use_tool`` (which must not
        # await while unwinding); held here so they are not garbage-collected mid-run.
        self._status_refreshes: set[asyncio.Task] = set()

    @property
    def engine_session_id(self) -> str | None:
        """The Claude conversation id through the provider-neutral driver contract."""
        return self._engine_session_id

    @property
    def kind(self) -> str | None:
        """"assistant" for an AI-drawer session, None for an ordinary coding
        session. ``self._assistant_api`` (the loopback HTTP client the ViberPit
        MCP tools call through) is the sole, pre-existing signal for this fact —
        every orchestrator call site that builds a driver passes it exactly when
        the session is assistant-kind — so this is a computed property rather
        than a second, parallel ``kind`` field that could drift from it."""
        return ASSISTANT_KIND if self._assistant_api is not None else None

    def _turn(self):
        return getattr(self._tr, "_turn_id", None) or "turn"

    @property
    def last_progress_at(self) -> float:
        """Timestamp of the last meaningful driver event (set at driver construction)."""
        return self._last_progress_at

    def diagnostic_snapshot(self) -> str:
        """Render what this driver's pump task is actually doing right now.

        Observability-only (never called on any recovery/action path): a turn can go
        silent for minutes with no local error and no SDK stream-death signature in the
        journal (2026-09-22, session 808f63fc — a single large Write's underlying model
        generation hung with zero events, only ever visible via the 300s stall watchdog
        after the fact). This gives the orchestrator's stall watchdog something to log
        well before that timeout trips, so the NEXT occurrence has real evidence — the
        live await chain — instead of just "no progress for N seconds".
        """
        turn_id = self._turn()
        bits = [
            f"turn={turn_id} active={self._turn_active} drain_alive={self.drain_alive} "
            f"in_api_backoff={self.in_api_backoff} silent_for={self._clock() - self._last_progress_at:.0f}s"
        ]
        if self._pump is not None:
            bits.append(format_task_dump([self._pump]))
        else:
            bits.append("<no pump task>")
        return "\n".join(bits)

    @property
    def drain_alive(self) -> bool:
        """True while the current turn's drain task is still running.

        The stall watchdog reads this to tell a *resolved* interrupt from one the SDK
        ignored. ``interrupt()`` flips ``_turn_active`` False immediately, but the
        subprocess only really stops when the drain unwinds and completes. If the drain
        is STILL alive a tick later with progress frozen, the interrupt didn't land (a
        wedged compaction subprocess) — the watchdog escalates that to a recompose
        instead of abandoning the zombie turn.
        """
        return self._pump is not None and not self._pump.done()

    def _turn_live(self) -> bool:
        """A turn is in flight: a prompt's pump is draining, or the idle listener is
        tracking a CLI-initiated turn (`_turn_active`). The one test that decides
        whether a new prompt starts now or waits."""
        return self.drain_alive or self._turn_active

    def in_flight_turn_ids(self) -> frozenset[str]:
        """Turn ids and transcript uuids of the turn still running (D-8): a fork there
        is refused. Empty between turns."""
        return self._tr.in_flight_ids()

    @property
    def awaiting_user_input(self) -> bool:
        """True when the turn is blocked inside ``_can_use_tool`` waiting on the human
        (a pending permission, ExitPlanMode plan approval, or AskUserQuestion).

        Such a turn is ``_turn_active`` with a frozen ``last_progress_at`` only because
        the user hasn't answered yet — it is NOT wedged, so the stall watchdog must skip
        it. Without this, a slow human reply trips a spurious ``[Request interrupted by
        user]``.
        """
        return bool(self._reg.pending(self.session_id)) or bool(
            self._qreg.pending(self.session_id))

    @property
    def in_api_backoff(self) -> bool:
        """True when the current turn is waiting on API rate-limit/backoff rather than
        genuinely wedged. The SDK can go silent during a 429/529 backoff without
        emitting a per-wait ApiRetry, so its progress clock freezes even though the turn
        is alive. The stall watchdog reads this to extend its timeout (issue #185).

        Two signals: the retrying flag (an ApiRetry was seen and no real event has
        resumed the turn yet) and an unexpired rate-limit reset stashed from a
        RateLimit event.
        """
        if self._retrying:
            return True
        if self._last_rate_reset is not None and self._clock() < self._last_rate_reset:
            return True
        return False

    def _note_progress(self, e) -> None:
        """Advance _last_progress_at only when e carries real content.

        Meaningful: TextDelta/ThinkingDelta with non-empty text, or any
        ToolCall/ToolResult/TurnEnd/Question/PermissionRequest.
        Empty-text deltas are NOT meaningful and must not advance the clock.
        """
        if isinstance(e, (ev.TextDelta, ev.ThinkingDelta)):
            if e.text:
                self._last_progress_at = self._clock()
        elif isinstance(e, (ev.ToolCall, ev.ToolResult, ev.TurnEnd, ev.Question, ev.PermissionRequest, ev.ApiRetry)):
            self._last_progress_at = self._clock()

    def current_status(self) -> str:
        """The rich derived status right now (no side effects). Used on WS attach
        (and, via the daemon RPC snapshot, by remote-mode attaches).

        Honors the last ``on_status`` overlay / persisted seed while the raw
        derivation still equals the base that produced it — so an attach after a
        parked "Answer needed" turn reports waiting_question, not the raw ``done``.
        Any real signal advance (a new turn, condensing, …) changes the raw
        derivation away from the base and supersedes the overlay automatically."""
        status = derive_status(self._dash_signals())
        if self._status_overlay is not None and self._status_overlay[0] == status:
            return self._status_overlay[1]
        return status

    def seed_status(self, persisted: str) -> None:
        """Adopt the orchestrator's persisted status as this driver's snapshot.

        A rebuilt driver (daemon restart, completion release → lazy reopen) starts
        with zeroed signals, so ``current_status`` derives ``idle`` and the attach
        snapshot contradicts the session card (an "Answer needed" card opened to a
        "Ready" session). Only resting hand-back statuses are adopted: mid-turn
        statuses can't be true on a fresh driver, and structured-pending ones
        (waiting_input / ready_review) advertise permission/plan cards that no
        longer exist to render. The seed rides the same (base, effective) overlay
        as ``_emit_status``, so the first real emit supersedes it."""
        if persisted not in SEEDABLE_STATUSES:
            return
        base = derive_status(self._dash_signals())
        if base != persisted:
            self._status_overlay = (base, persisted)

    def pending_foreground_prompt(self) -> str | None:
        """The active foreground prompt iff a turn is live and has produced no durable
        output yet — safe to re-send after a deploy/crash kill without duplicating
        work. Returns None once the turn has emitted text or run a tool."""
        if self._turn_active and not self._turn_produced_output:
            return self._last_user_text
        return None

    async def _on_pre_compact(self, input=None, tool_use_id=None, ctx=None) -> dict:
        """SDK PreCompact hook: compaction is starting. Stamp the start, advertise the
        learned expected duration to the UI, flip the status. Never blocks compaction."""
        self._condense_started_at = self._clock()
        self._condensing = True
        # Compaction may summarize the last <ccswitch-context> header away, so the
        # dedupe can no longer claim the model knows the route — re-announce it on
        # the next prompt. Same invariant as the /clear reset in reconnect(): drop
        # the dedupe whenever the model's memory of the header may be gone. The cost
        # of being wrong here is one repeated header; the cost of not resetting is a
        # model that has silently lost the user's location for the rest of the page
        # visit.
        self._last_context_header = None
        est: float | None = None
        if self._get_condense_estimate is not None:
            try:
                est = await self._get_condense_estimate()
            except Exception:
                log.warning("driver.get_condense_estimate failed session=%s", self.session_id, exc_info=True)
        self._emit(ev.Condensing(active=True, expected_ms=est))
        await self._emit_status()
        return {}

    async def _consume_condensing(self, e) -> None:
        """Toggle the flag, record a real boundary's duration, forward to the UI."""
        self._condensing = e.active
        if not e.active and self._condense_started_at is not None:
            ms = (self._clock() - self._condense_started_at) * 1000
            self._condense_started_at = None
            if self._on_record_condense_ms is not None:
                try:
                    await self._on_record_condense_ms(ms)
                except Exception:
                    log.warning("driver.record_condense_ms failed session=%s", self.session_id, exc_info=True)
        await self._emit_status()
        self._emit(e)   # forward so the UI clears the bar

    async def _emit_status(self, count: int | None = None) -> None:
        """Single status emitter — ONE truth to BOTH consumers.

        Derives the raw dashboard status, lets the orchestrator's ``on_status``
        callback apply its transcript-level overlays (parked ``done`` →
        waiting_external / waiting_question, the terminal ``ended`` guard) by
        RETURNING the final status, then broadcasts that same final value as the
        live Status event (the in-session StatusBar). Emitting the raw status
        BEFORE the callback was the list/session mismatch: the card read
        "Answer needed" (overlaid waiting_question) while the open session read
        "Your turn" (raw ``done``). The overlay is remembered as a
        (base, effective) pair so ``current_status`` reports it too — see there.
        `count` is the queue depth shown in the busy label; defaults to the live
        queue length. Best-effort on the callback: a failure must never break
        the session loop (the raw status is emitted instead).
        """
        sig = self._dash_signals()
        status = derive_status(sig)
        n = len(self._queue) if count is None else count
        # DIAGNOSTIC (temporary): trace the raw status + the signals that produced
        # it, to tell a genuine idle/done from a "Ready" the UI fell back to. Logs
        # the inputs to derive_status plus the staleness clock the stall watchdog
        # uses, so a session that looks idle while monitoring is identifiable.
        # Gated by VIBERPIT_STATUS_TRACE (off by default — fires on every emit).
        # Remove once the false-"Ready" question is settled.
        if _STATUS_TRACE:
            log.info(
                "status.derive session=%s status=%s turn_active=%s turns_completed=%s "
                "last_outcome=%s pending_perm=%s pending_q=%s pending_plan=%s "
                "awaiting_user=%s idle_age=%.1f queue=%d",
                self.session_id, status, sig.turn_active, sig.turns_completed,
                sig.last_turn_outcome, sig.pending_permission, sig.pending_question,
                sig.pending_plan, self.awaiting_user_input,
                self._clock() - self._last_progress_at, n,
            )
        final = status
        if self._on_status is not None:
            try:
                # isinstance guard: legacy callbacks (and test stubs) return None —
                # anything that isn't a status string means "no overlay".
                ret = await self._on_status(self.session_id, status)
                if isinstance(ret, str) and ret:
                    final = ret
            except Exception:
                log.warning("driver.on_status failed session=%s", self.session_id, exc_info=True)
        self._status_overlay = (status, final) if final != status else None
        self._emit(ev.Status(state=final, count=n))

    @staticmethod
    def _normalize_option(opt) -> dict:
        """Normalize a question option to a dict with at least a 'label' key."""
        if isinstance(opt, dict):
            return opt
        return {"label": str(opt)}

    @staticmethod
    def _typed_reply_note(modes: Iterable[str]) -> list[str]:
        """The trailing reply note, once, when any answer was typed (not a pick)."""
        return [TYPED_REPLY_NOTE] if any(m in _TYPED_ANSWER_MODES for m in modes) else []

    @staticmethod
    def _format_answer_message(q_text: str, selected: list[str], mode: str) -> str:
        """Single-question deny-message body, framed by answer mode."""
        answer_str = ", ".join(selected)
        if mode == QUESTION_MODE_AUTOPILOT:
            return f"{AUTOPILOT_ANSWER_PREFIX} {q_text} → {answer_str}"
        if mode == "chat":
            return f"[User wants to discuss rather than pick an option] {answer_str}\n{TYPED_REPLY_NOTE}"
        if mode == "freeform":
            return f"[User answered in their own words] {q_text} → {answer_str}\n{TYPED_REPLY_NOTE}"
        return f"[User answered via the question UI] {q_text} → {answer_str}"

    @staticmethod
    def _format_answer_line(q_text: str, selected: list[str], mode: str) -> str:
        """Per-question line for the multi-question deny message, framed by mode."""
        answer_str = ", ".join(selected)
        if mode == QUESTION_MODE_AUTOPILOT:
            return f"- {q_text} → (autopilot's pick, not the owner's) {answer_str}"
        if mode == "chat":
            return f"- {q_text} → (discussing) {answer_str}"
        if mode == "freeform":
            return f"- {q_text} → (in their own words) {answer_str}"
        return f"- {q_text} → {answer_str}"

    async def _handle_ask_user_question(self, tool_input: dict, turn_id: str,
                                        parent_tool_use_id: str | None = None,
                                        tool_use_id: str | None = None) -> PermissionResultDeny:
        """Block the SDK callback, emit ev.Question events, await user answers.

        The SDK offers no channel to return an answer via PermissionResultAllow; the
        only way to feed the answer back to the model is through PermissionResultDeny
        whose `message` the model receives as the tool result text.
        """
        raw_questions = tool_input.get("questions") or []
        if not raw_questions:
            # Malformed call — deny immediately with a note.
            return PermissionResultDeny(message="[User answered via the question UI] (no questions provided)")

        # For each question in the tool call, register a pending entry and emit the event.
        pending: list[tuple[dict, asyncio.Future]] = []
        qids: list[str] = []
        for q in raw_questions:
            header = q.get("header") or ""
            question_text = q.get("question") or ""
            raw_opts = q.get("options") or []
            options = [self._normalize_option(o) for o in raw_opts]
            multi_select = bool(q.get("multiSelect", False))

            qid, fut = self._qreg.request(
                self.session_id, turn_id, header, question_text, options, multi_select,
                self.identity, parent_tool_use_id=parent_tool_use_id,
            )
            qids.append(qid)
            self._emit(ev.Question(
                question_id=qid,
                turn_id=turn_id,
                header=header,
                question=question_text,
                options=options,
                multi_select=multi_select,
                parent_tool_use_id=parent_tool_use_id,
            ))
            # Emit QuestionResolved the moment THIS future settles (answered or
            # dismissed) — per-question, not after the whole gather, so a reattach
            # between the answers of a multi-question call only resurrects the
            # genuinely-unanswered cards. The resolution must be an event on the
            # same stream as the Question frame: the daemon ring replays that frame
            # on a mid-turn reattach, and without a QuestionResolved after it an
            # already-answered question resurrects as pending (and other live tabs
            # never learn it was answered).
            fut.add_done_callback(
                functools.partial(self._emit_question_resolved, qid, turn_id))
            pending.append((q, fut))

        # A question is now pending for the user → waiting_input.
        await self._emit_status()

        # Await all answers concurrently (gather preserves order).
        # Each future resolves to (selected, mode) or None (dismissed).
        futs = [fut for _, fut in pending]
        try:
            answers: list[tuple[list[str], str] | None] = await asyncio.gather(*futs)
        except asyncio.CancelledError:
            # The SDK cancels this handler when the CLI settled the ask itself — someone
            # answered it in the Claude app (Remote Control). Clear the cards now,
            # synchronously, then let the cancellation unwind.
            self._settle_cancelled_questions(
                [(q, qid) for (q, _), qid in zip(pending, qids)], turn_id, tool_use_id)
            raise

        # Question(s) resolved → back to in_progress.
        await self._emit_status()

        # Build the deny message.
        questions_list = [q for q, _ in pending]
        if any(a is not None and a[1] == QUESTION_MODE_INTERRUPTED for a in answers):
            # A daemon restart closed the driver (#2922): nobody answered OR refused.
            # The card is re-offered after the restart and its answer arrives as a
            # new prompt, so the agent must wait rather than read a dismissal.
            # An answer given before the restart (a multi-question call) still counts.
            lines = [RESTART_ASK_MESSAGE]
            for q_obj, answer in zip(questions_list, answers):
                q_text = q_obj.get("question") or ""
                if answer is None or answer[1] == QUESTION_MODE_INTERRUPTED:
                    lines.append(f"- {q_text} → (not answered yet)")
                else:
                    lines.append(self._format_answer_line(q_text, *answer))
            return PermissionResultDeny(message="\n".join(lines))
        if len(questions_list) == 1:
            q_text = questions_list[0].get("question") or ""
            answer = answers[0]
            if answer is None:
                msg = f"[User dismissed the question UI] {q_text} → (dismissed — user did not answer)"
            else:
                selected, mode = answer
                msg = self._format_answer_message(q_text, selected, mode)
        else:
            all_dismissed = all(a is None for a in answers)
            prefix = ("[User dismissed the question UI]" if all_dismissed
                      else AUTOPILOT_ANSWER_PREFIX if any(
                          a is not None and a[1] == QUESTION_MODE_AUTOPILOT for a in answers)
                      else "[User answered via the question UI]")
            lines = [prefix]
            for q_obj, answer in zip(questions_list, answers):
                q_text = q_obj.get("question") or ""
                if answer is None:
                    lines.append(f"- {q_text} → (dismissed — user did not answer)")
                else:
                    selected, mode = answer
                    lines.append(self._format_answer_line(q_text, selected, mode))
            lines += self._typed_reply_note(a[1] for a in answers if a is not None)
            msg = "\n".join(lines)

        return PermissionResultDeny(message=msg)

    def _cancel_via(self) -> str | None:
        """Who settled an ask whose waiter was cancelled. Our own teardown settles
        every ask through ``deny_all`` before anything is cancelled, so a cancel that
        still finds the ask pending — outside a close — is the SDK relaying the CLI's
        ``control_cancel_request``: the ask was answered in the Claude app."""
        return None if self._closing else answered_elsewhere.VIA_CLAUDE_APP

    def _settle_cancelled_permission(self, perm_id: str, turn_id: str,
                                     fut: asyncio.Future, tool_use_id: str | None) -> None:
        """A ``can_use_tool`` parked on *perm_id* was cancelled. Synchronous by design
        (it runs while a CancelledError unwinds): resolve the card on the stream, drop
        it from the registry and schedule the status refresh. Never raises."""
        try:
            if self._reg.settle_elsewhere(perm_id):
                via = self._cancel_via()
                self._emit(ev.PermissionResolved(
                    perm_id, turn_id, None if via else False, via=via))
                if via and tool_use_id:
                    self._answered_elsewhere[tool_use_id] = {
                        "kind": "permission", "perm_id": perm_id, "turn_id": turn_id}
                log.info("driver: permission settled outside ViberPit session=%s perm=%s via=%s",
                         self.session_id, perm_id, via)
            elif fut.done() and not fut.cancelled():
                # A ViberPit decision landed just before the cancel: report it as usual.
                self._emit(ev.PermissionResolved(perm_id, turn_id, bool(fut.result())))
            self._schedule_status_refresh()
        except Exception:
            log.warning("driver: settling a cancelled permission failed session=%s perm=%s",
                        self.session_id, perm_id, exc_info=True)

    def _settle_cancelled_questions(self, asked: list[tuple[dict, str]], turn_id: str,
                                    tool_use_id: str | None) -> None:
        """The AskUserQuestion twin of :meth:`_settle_cancelled_permission`. A question
        already answered in ViberPit emitted its own QuestionResolved (done-callback);
        only the still-pending ones are resolved here."""
        try:
            via = self._cancel_via()
            settled: list[tuple[dict, str]] = []
            for q, qid in asked:
                if not self._qreg.settle_elsewhere(qid):
                    continue
                settled.append((q, qid))
                self._emit(ev.QuestionResolved(
                    question_id=qid, turn_id=turn_id, selected=None,
                    mode="option" if via else "dismissed", via=via))
            if settled and via and tool_use_id:
                self._answered_elsewhere[tool_use_id] = {
                    "kind": "question", "turn_id": turn_id, "questions": settled}
            if settled:
                log.info("driver: question(s) settled outside ViberPit session=%s n=%d via=%s",
                         self.session_id, len(settled), via)
            self._schedule_status_refresh()
        except Exception:
            log.warning("driver: settling cancelled questions failed session=%s",
                        self.session_id, exc_info=True)

    def _schedule_status_refresh(self) -> None:
        """Run :meth:`_emit_status` soon, as a tracked task — the caller is unwinding a
        cancellation and must not await. Skipped once the driver is closing: its own
        teardown reports the final status."""
        if self._closing:
            return
        task = asyncio.get_running_loop().create_task(self._emit_status())
        self._status_refreshes.add(task)
        task.add_done_callback(self._status_refreshes.discard)

    def _settle_answered_elsewhere(self, result: ev.ToolResult) -> None:
        """The tool_result of an ask answered in the Claude app arrived: emit a second
        resolution for the same card carrying what was chosen, as far as the result
        shows it. Best-effort — an unreadable answer leaves the first frame standing."""
        rec = self._answered_elsewhere.pop(result.tool_id, None)
        if rec is None:
            return
        content = (result.payload or {}).get("content")
        via = answered_elsewhere.VIA_CLAUDE_APP
        try:
            if rec["kind"] == "permission":
                self._emit(ev.PermissionResolved(
                    rec["perm_id"], rec["turn_id"],
                    answered_elsewhere.permission_allowed(result.ok, content), via=via))
                return
            asked = rec["questions"]
            answers = answered_elsewhere.question_answers(content, [q for q, _ in asked])
            for (_, qid), selected in zip(asked, answers):
                if selected is not None:
                    self._emit(ev.QuestionResolved(
                        question_id=qid, turn_id=rec["turn_id"], selected=selected,
                        mode="option", via=via))
        except Exception:
            log.warning("driver: reading an answered-elsewhere outcome failed session=%s",
                        self.session_id, exc_info=True)

    def _emit_question_resolved(self, question_id: str, turn_id: str,
                                fut: asyncio.Future) -> None:
        """Done-callback for a question future: broadcast the resolution.

        The future resolves to (selected, mode) or None (dismissed via deny_all).
        A cancelled future (driver torn down mid-question) emits nothing — there
        is no resolution to report. Best-effort: a broadcast failure must never
        propagate into asyncio's callback machinery."""
        if fut.cancelled():
            return
        try:
            res = fut.result()
            selected, mode = res if res is not None else (None, "dismissed")
            if mode == QUESTION_MODE_INTERRUPTED:
                selected = None   # nobody answered — the card is re-offered (#2922)
            self._emit(ev.QuestionResolved(
                question_id=question_id, turn_id=turn_id,
                selected=selected, mode=mode))
        except Exception:
            log.warning("driver: QuestionResolved emit failed session=%s qid=%s",
                        self.session_id, question_id, exc_info=True)

    @property
    def identity(self) -> str:
        """The identity AskUserQuestion / permission asks are registered under and
        resolved against (see QuestionRegistry.resolve / PermissionRegistry.resolve)."""
        return self._identity

    @identity.setter
    def identity(self, value: str) -> None:
        """Re-thread the driver AND its already-pending asks to *value*.

        The registries snapshot ``self.identity`` at request time, so upgrading only
        the attribute (what orchestrator._rethread_identity does when a real user
        attaches to a driver an internal path built under "system") stranded every
        question or permission raised before that attach: still listed as pending,
        yet every answer rejected as an identity mismatch. Cascading here keeps the
        attribute and the registries a single source of truth — whoever the driver
        now belongs to owns everything it is waiting on.
        """
        old = self._identity
        self._identity = value
        if old == value:
            return
        self._qreg.rethread_identity(self.session_id, old, value)
        self._reg.rethread_identity(self.session_id, old, value)

    def answer_question(self, question_id: str, selected: list[str], identity: str,
                        mode: str = "option") -> bool:
        """Resolve a pending question with the user's selection and mode. Mirrors resolve_permission.

        Passes session_id so the registry can reconcile a replay-derived question id
        (from a transcript-rebuilt card on reattach) onto the live pending waiter.
        """
        return self._qreg.resolve(question_id, selected, identity, mode,
                                  session_id=self.session_id)

    def pending_questions(self) -> list[dict]:
        """Return still-pending question payloads for this session (parallel to pending permissions).

        Each entry has: question_id, turn_id, header, question, options, multi_select.
        Used by the WS bridge to re-emit question events on client reattach.
        """
        return self._qreg.pending(self.session_id)

    def _reset_turn_flags(self) -> None:
        """Clear every turn-scoped flag so none outlives the turn that set it.

        Called from BOTH turn-teardown paths — ``_drain``'s ``finally`` (the normal
        end) and ``interrupt()`` (a Stop / stall-watchdog kill). Keeping the reset in
        one place is what stops the two sites drifting: ``interrupt()`` used to skip
        ``_condensing``, and because ``derive_status`` ranks ``condensing`` ABOVE
        ``turn_active``, an interrupt during compaction stranded the dashboard status on
        'condensing' forever (the card never left "Condensing…" until a fresh prompt
        rebuilt the turn). ``_retrying`` is masked by the ``turn_active`` check so its
        omission was harmless, but it belongs to the same turn-scoped class — reset it
        here too rather than rely on the masking.
        """
        self._retrying = False
        self._condensing = False
        self._condense_started_at = None
        self._pending_hand_back_reason = None
        # An answered-elsewhere ask whose tool_result never came (the turn was stopped)
        # has nothing left to report.
        self._answered_elsewhere.clear()

    def _dash_signals(self) -> StatusSignals:
        """Snapshot the live driver state into the inputs of derive_status."""
        perms = self._reg.pending(self.session_id)
        return StatusSignals(
            turn_active=self._turn_active,
            pending_permission=bool(perms),
            pending_question=bool(self._qreg.pending(self.session_id)),
            pending_plan=any(p.get("tool") == "ExitPlanMode" for p in perms),
            turns_completed=self._turns_completed,
            last_turn_outcome=self._last_turn_outcome,
            retrying=self._retrying,
            condensing=self._condensing,
        )

    async def _can_use_tool(self, tool_name, tool_input, ctx=None):
        turn_id = self._turn()
        # A sub-agent's request names its task id as ctx.agent_id (== task_started.task_id,
        # verified 2026-09-11); map it to the spawning Task call so the card can render
        # inside that sub-agent's thread. Best-effort: unmapped → unattributed, as before.
        agent_id = getattr(ctx, "agent_id", None) if ctx is not None else None
        pid = self.subagent_tool_use_id(agent_id) if agent_id is not None else None
        if self._sandbox:
            # D-23: the CLI sandbox wraps Bash only; file tools and third-party MCP tools
            # are confined here too (the spawn's PreToolUse hook is the binding layer).
            from server.permission_rules.patterns import FILE_TOOLS
            why = sandbox_mod.confine_tool(tool_name, tool_input, self.cwd,
                                           tmpdir=(self._sandbox_tmp.tmp
                                                   if self._sandbox_tmp else None))
            if why is None and tool_name in FILE_TOOLS and self._sandbox_gate is not None:
                why = self._sandbox_gate.write_blocked()
            if why is not None:
                log.info("driver._can_use_tool: sandbox denied tool=%s session=%s",
                         tool_name, self.session_id)
                return PermissionResultDeny(message=why)
        if tool_name == "AskUserQuestion":
            return await self._handle_ask_user_question(
                tool_input, turn_id, parent_tool_use_id=pid,
                tool_use_id=getattr(ctx, "tool_use_id", None) if ctx is not None else None)
        if is_assistant_kind(self.kind) and not is_mcp_tool(tool_name):
            # An assistant-kind session's model is scoped to our own MCP
            # server only (spec §4.4) — anything else (Bash, a third-party MCP
            # server, …) is a hard deny with no card: this is a programming
            # error / prompt-injection surface, not a user decision, so it never
            # touches the registry or emits a PermissionRequest event.
            #
            # `is_mcp_tool` accepts the pre-rebrand prefix too. A resumed assistant
            # thread that was started before the flip can still name a tool the old
            # way, and denying it here would break the drawer for that thread while
            # protecting nothing: the name resolves to the same TOOL_SPECS entry.
            log.warning("driver._can_use_tool: assistant session=%s attempted out-of-surface "
                        "tool=%s", self.session_id, tool_name)
            return PermissionResultDeny(
                message=f"assistant sessions may only use {brand.NAME} tools")
        # Lazy import: server.assistant.tools does not import server.sessions, but
        # keeping this at call time avoids a module-load-order cycle (mirrors
        # PermissionRegistry.request's own lazy import of the same module).
        from server.assistant import tools as assistant_tools
        items = await assistant_tools.card_items(tool_name, tool_input)
        perm_id, fut, always_allowed = await self._reg.request(
            self.session_id, turn_id, tool_name, tool_input,
            mode=self.mode, denylist=self.denylist, identity=self.identity,
            items=items, parent_tool_use_id=pid, cwd=self.cwd)
        if perm_id is not None:
            self._emit(ev.PermissionRequest(
                perm_id, turn_id, tool_name, ev.tool_kind(tool_name),
                tool_input, plan=(tool_name == "ExitPlanMode"), always_allowed=always_allowed,
                items=items, parent_tool_use_id=pid,
                rule_suggestions=self._reg.suggestions_for(perm_id),
                session_grant_effective=self._reg.session_grant_effective_for(perm_id)))
            # A prompt is now pending for the user → waiting_input / ready_review.
            await self._emit_status()
        try:
            allowed = await fut
        except asyncio.CancelledError:
            # See _handle_ask_user_question: the CLI settled this prompt itself (it was
            # answered in the Claude app) or the driver is tearing down. Clear the card
            # now, synchronously, then let the cancellation unwind.
            if perm_id is not None:
                self._settle_cancelled_permission(
                    perm_id, turn_id, fut,
                    getattr(ctx, "tool_use_id", None) if ctx is not None else None)
            raise
        # Broadcast the resolution so it rides the same stream as the request
        # frame — the daemon ring replays that frame on a mid-turn reattach, and
        # without a PermissionResolved after it an already-decided permission
        # resurrects in every reattached client's pinned panel (and other live
        # tabs never learn it was decided). Mirrors QuestionResolved. Gated on
        # perm_id: an auto-approved tool never emitted a request, so there is no
        # card to clear.
        if perm_id is not None:
            self._emit(ev.PermissionResolved(perm_id, turn_id, allowed))
        # Decision made; the perm is no longer pending → back to in_progress.
        await self._emit_status()
        if allowed:
            return PermissionResultAllow()
        # A deny raised by `send_prompt` carries the user's own words (see
        # PROMPT_STEER_DENY_PREFIX), as does a card deny with a comment (see
        # USER_DENY_COMMENT_PREFIX); a plain card deny or a Stop carries nothing and
        # keeps the generic string.
        return PermissionResultDeny(
            message=self._reg.take_deny_reason(perm_id) or "denied by user")

    async def _locate_transcript(self, session: str, *, phase: str) -> str | None:
        """The transcript for CLI *session*, or None — answered within
        ``_RESUME_REPAIR_BUDGET_S`` no matter how slow the account store is.

        The cwd fast path stats one file; the glob fallback walks every project dir,
        which over an sshfs-mounted store took long enough under a restart's resume
        burst to eat the whole 90s driver-start budget (#3575). An overrun answers
        None (the thread finishes on its own; its answer is dropped)."""
        lookup = asyncio.ensure_future(
            asyncio.to_thread(find_transcript, self.config_dir, session, self.cwd))
        if await bounded_wait(lookup, timeout=_RESUME_REPAIR_BUDGET_S, phase=phase) \
                and not lookup.cancelled() and lookup.exception() is None:
            return lookup.result()
        if not lookup.done() or lookup.cancelled():
            log.info("%s: transcript lookup for session=%s not done within %.0fs — "
                     "skipping", phase, self.session_id, _RESUME_REPAIR_BUDGET_S)
        return None

    async def start(self):
        if await self._automation_fence.enter():
            # A durable close proof for the previous driver establishes that no
            # managed historical task survived into this resumed execution.
            self._automation_observation_complete = True
        # A turn interrupted mid-tool-call (manual Stop, stall-watchdog, or a deploy
        # drain that cancels the drain before the CLI writes its synthetic
        # "[Request interrupted by user for tool use]" result) leaves an ORPHANED
        # tool_use as the transcript tail. On resume the CLI rejects that state with
        # error_during_execution / [ede_diagnostic] and every turn dead-ends. Heal it
        # before handing the session back to the SDK. Best-effort — never block start.
        # A fork's `resume` is the SOURCE's transcript: never repair it from here.
        # The source may be mid-turn (its tail a live tool_use), and the cut point is
        # a settled, tool-free entry anyway.
        # The LOOKUP is what can be slow (a glob over an sshfs-mounted projects tree,
        # #3575), so only it is budgeted: a late answer is dropped and the repair is
        # skipped, rather than appending to a transcript the CLI may already own.
        if self.resume and not self._fork_resume_at and self.config_dir:
            text = RESTART_INTERRUPT_TEXT if self._resumed_after_restart else INTERRUPT_TEXT
            path = await self._locate_transcript(self.resume, phase="driver.start.repair")
            if path:
                try:
                    await asyncio.to_thread(
                        functools.partial(repair_transcript, text=text), path)
                except Exception:
                    log.warning("driver.start: transcript repair failed session=%s",
                                self.session_id, exc_info=True)
        # A resumed CLI reuses the session id's SessionStart env file, which can be
        # left holding NUL bytes; the CLI prepends it to every Bash call and each
        # one would then fail (#3501). A fork runs under a new id: nothing to scrub.
        # Budgeted like the lookup above; the scrub is an atomic replace, so one
        # that finishes after we stop waiting is harmless.
        if self.resume and not self._fork_resume_at:
            env_scrub = asyncio.ensure_future(
                asyncio.to_thread(repair_session_env, self.config_dir, self.resume))
            if not await bounded_wait(env_scrub, timeout=_RESUME_REPAIR_BUDGET_S,
                                      phase="driver.start.session_env"):
                log.info("driver.start: session-env repair skipped session=%s: "
                         "not done within %.0fs", self.session_id, _RESUME_REPAIR_BUDGET_S)
        fork_kw: dict = {}
        if self.resume and self._fork_resume_at:
            fork_kw = {"fork_session": True,
                       "extra_args": {"resume-session-at": self._fork_resume_at}}
        if self._sandbox:
            if not sandbox_mod.sandbox_enabled():
                # Kill switch off (D-23): a session that asked for the sandbox is
                # refused — held, never spawned plain. No CLI is started.
                reason = "the sandbox is turned off on this host"
                log_event(log, logging.INFO, "sandbox.start_refused",
                          session_id=self.session_id, reason=reason)
                self._closing = True
                self._stream_ended = True
                await self._report_sandbox(sandbox_mod.STATE_FAILED, reason)
                raise sandbox_mod.SandboxError(sandbox_mod.SANDBOX_DISABLED, reason)
            # The managed bwrap copy the CLI is about to run must still sit in a
            # root-owned chain (#3367 fix round 1): re-read now, not trusted from the
            # cached preflight. Held, never spawned with a swappable binary.
            unsafe = await asyncio.to_thread(sandbox_mod.bwrap_copy_spawn_problem)
            if unsafe is not None:
                log_event(log, logging.INFO, "sandbox.start_refused",
                          session_id=self.session_id, reason=unsafe)
                self._closing = True
                self._stream_ended = True
                await self._report_sandbox(sandbox_mod.STATE_FAILED, unsafe)
                raise sandbox_mod.SandboxError(sandbox_mod.SANDBOX_START_FAILED, unsafe)
            # The orchestrator's factory merges the sandbox block and env for exactly
            # this flag, so the spawn that carries the block is the one verified below.
            fork_kw["sandbox"] = True
            fork_kw["sandbox_gate"] = self._sandbox_gate
            # Its own temp root (#3367): t/ is CLAUDE_CODE_TMPDIR, s/ the CLI's TMPDIR
            # (proxy sockets), created private for this CLI.
            self._sandbox_tmp = await asyncio.to_thread(sandbox_mod.prepare_session_tmp,
                                                        self.session_id)
            fork_kw["sandbox_tmp"] = self._sandbox_tmp
            await self._report_sandbox(sandbox_mod.STATE_PENDING, None)
        if _accepts_kwarg(self._factory, "stderr"):
            fork_kw["stderr"] = self._stderr_tail.append
        client = self._factory(self.cwd, self.config_dir, self._can_use_tool, self.mode,
                               self.resume, on_pre_compact=self._on_pre_compact, **fork_kw)
        if inspect.isawaitable(client):
            client = await client
        self._client = client
        try:
            if self._sandbox:
                await self._enter_sandboxed()
            else:
                await self._client.__aenter__()
        except ProcessError as exc:
            if isinstance(exc, ClaudeCliExited):
                raise
            raise ClaudeCliExited(exc.exit_code, self._stderr_excerpt()) from exc
        self._source = _MessageSource(self._client)
        self._closing = False
        self._start_listener()
        self._start_mcp_settle()
        await self._report_model_options()
        await self._apply_mcp_tool_denies()

    # ── Sandbox (D-23) ───────────────────────────────────────────────────────────

    async def _enter_sandboxed(self) -> None:
        """Connect a sandboxed CLI and prove the sandbox runs before anything can: a
        spawn the CLI refused (``failIfUnavailable``) or a ``get_sandbox_dialog`` that
        fails, is absent or errors closes the client and raises ``SandboxError``. Never
        retried here, least of all without the sandbox (spike §2.5)."""
        client = self._client
        assert client is not None   # start() assigned it
        try:
            await client.__aenter__()
        except Exception as exc:
            refusal = sandbox_mod.startup_failure(self._sandbox_failure_texts(exc))
            if refusal is None:
                raise   # not the sandbox's refusal: the existing start-failure paths own it
            log_event(log, logging.INFO, "sandbox.start_refused",
                      session_id=self.session_id, reason=refusal)
            await self._abort_sandboxed_start()
            await self._report_sandbox(sandbox_mod.STATE_FAILED, refusal)
            raise sandbox_mod.SandboxError(sandbox_mod.SANDBOX_START_FAILED, refusal) from exc
        verdict = await self._read_sandbox_dialog()
        if verdict.ok:
            log_event(log, logging.INFO, "sandbox.verified", session_id=self.session_id)
            if self._sandbox_gate is not None:
                # A fresh CLI has no sandboxed process running: every one dies with the
                # CLI that spawned it (bwrap --die-with-parent), so empty is true now.
                self._sandbox_gate.known = True
            await self._report_sandbox(sandbox_mod.STATE_ACTIVE, None)
            return
        # The CLI may have answered initialize and then refused: its own words win.
        refusal = sandbox_mod.startup_failure(self._sandbox_failure_texts(None))
        reason = refusal or verdict.reason or "the sandbox could not be verified"
        if refusal is None and not verdict.expected:
            # The host passed preflight and the CLI did not refuse, yet the check failed:
            # an anomaly (a reshaped @internal reply, settings not applied). One bare event
            # name, the cause in the fields, so the sink files one issue per cause.
            log_event(log, logging.WARNING, "sandbox.verify_failed",
                      session_id=self.session_id, reason=reason)
        else:
            log_event(log, logging.INFO, "sandbox.unavailable",
                      session_id=self.session_id, reason=reason)
        await self._abort_sandboxed_start()
        await self._report_sandbox(sandbox_mod.STATE_FAILED, reason)
        raise sandbox_mod.SandboxError(sandbox_mod.SANDBOX_UNVERIFIED, reason)

    async def _read_sandbox_dialog(self) -> sandbox_mod.DialogVerdict:
        """One ``get_sandbox_dialog`` on the control channel (the ``apply_flag_settings``
        seam), checked against spike §2.4. The request is ``@internal``: no channel, a
        refusal or a timeout fails the check like any unmet condition."""
        send = getattr(getattr(self._client, "_query", None), "_send_control_request", None)
        if send is None:
            return sandbox_mod.DialogVerdict(
                False, "the SDK client has no control channel, so the sandbox could not "
                       "be verified")
        try:
            resp = await send({"subtype": "get_sandbox_dialog"},
                              timeout=sandbox_mod.SANDBOX_CONTROL_TIMEOUT_S)
        except Exception as exc:
            return sandbox_mod.DialogVerdict(False, f"get_sandbox_dialog failed: {exc}")
        return sandbox_mod.check_dialog(
            resp, cwd=self.cwd, config_dir=self.config_dir,
            sock_dir=self._sandbox_tmp.sock if self._sandbox_tmp else None)

    def _stderr_excerpt(self) -> str:
        """The CLI's last stderr lines, bounded and with credential-shaped values
        removed: safe to log and to carry on an exception."""
        lines = [ln.rstrip() for ln in list(self._stderr_tail)[-_STDERR_EXCERPT_LINES:]]
        text = "\n".join(ln for ln in lines if ln)
        if len(text) > _STDERR_EXCERPT_CHARS:
            text = "…" + text[-_STDERR_EXCERPT_CHARS:]
        return _redact_secret_shapes(text)

    def _sandbox_failure_texts(self, exc: BaseException | None) -> list[str]:
        """Everything that may carry the CLI's sandbox refusal: the exception chain, the
        SDK's last error result (``startup_failure_reason``'s message) and stderr."""
        texts: list[str] = [str(e) for e in iter_exception_chain(exc)] if exc else []
        last = getattr(getattr(self._client, "_query", None), "_last_error_result_text",
                       None)
        if isinstance(last, str):
            texts.append(last)
        texts.extend(self._stderr_tail)
        return texts

    async def _abort_sandboxed_start(self) -> None:
        """Close the CLI of a sandboxed start that failed, before start() raises: no
        build site may be left holding a live, unverified process. Bounded like
        ``aclose``'s own exit; the client is dropped so a later ``aclose`` has nothing
        left to exit."""
        self._closing = True
        self._stream_ended = True
        client, self._client = self._client, None
        if client is None:
            return
        closing = asyncio.ensure_future(client.__aexit__(None, None, None))
        await bounded_wait(closing, timeout=_CLOSE_AEXIT_TIMEOUT_S,
                           phase=f"driver.sandbox_abort:{self.session_id}")
        await self._remove_sandbox_tmp()

    def _note_background(self, e) -> bool:
        """Track a BackgroundTaskStarted / Ended event; True when the backgrounded set
        changed (a foreground Bash is a local_bash task too, and does not count). A
        sandboxed session's gate holds the same tasks until they end."""
        if isinstance(e, ev.BackgroundTaskStarted):
            if not e.backgrounded:
                return False
            self._subagent_tasks[e.tool_use_id] = e.task_id
            if self._sandbox_gate is not None:
                self._sandbox_gate.background_started(e.tool_use_id)
            return True
        if self._sandbox_gate is not None:
            self._sandbox_gate.background_ended(e.tool_use_id)
        return self._subagent_tasks.pop(e.tool_use_id, None) is not None

    async def _remove_sandbox_tmp(self) -> None:
        """The CLI is gone: drop its private temp root (close, archive, respawn)."""
        if self._sandbox_tmp is None:
            return
        self._sandbox_tmp = None
        await asyncio.to_thread(sandbox_mod.remove_session_tmp, self.session_id)

    async def _report_sandbox(self, state: str, reason: str | None) -> None:
        if self._on_sandbox_state is None:
            return
        try:
            await self._on_sandbox_state(self.session_id, state, reason)
        except Exception:
            log.info("on_sandbox_state failed session=%s", self.session_id, exc_info=True)

    async def send_prompt(self, text: str, images: list[dict] | None = None, *,
                          interrupt: bool = False,
                          context: PromptContext | None = None,
                          origin: PromptOrigin | None = None):
        """Send a prompt. While a turn is live it joins the FIFO queue — unless
        ``interrupt`` is set, in which case the live turn is stopped and this prompt
        runs NEXT ("interrupt and post"), ahead of anything already queued.

        ``context`` (assistant sessions only, spec §4.5) is the composer's route chip.
        It rides along in the queue entry even when this prompt does not start
        immediately: a follow-up sent while the assistant is still working is a normal
        interaction, and it must not lose its header or its chip. Rendering and dedupe
        happen in ``_start_turn`` when the turn actually starts, never here."""
        await self._automation_fence.enter()
        if self._client is None:
            raise RuntimeError("ClaudeAgentDriver.send_prompt called before start()")
        images = images or []
        if interrupt and self._turn_live():
            # Queue-head insert BEFORE the interrupt: the SDK interrupt awaits the
            # CLI's control response, and the interrupted turn's ResultMessage can
            # reach the pump during that await — its _end_turn pops the head, so
            # the head must already be this prompt or a surviving queued one runs
            # first. Never _start_turn directly here: a pump started before that
            # result is consumed reads it as its own and closes the fresh turn.
            # The interrupt also denies any parked permission/question, so the text
            # is a fresh prompt — the answer short-circuit below must not see it.
            self._queue.insert(0, (text, images, context, origin))
            log.info("driver.send_prompt: interrupt-and-post session=%s queue_depth=%d",
                     self.session_id, len(self._queue))
            await self.interrupt(keep_queue=True)
            return
        # A pending AskUserQuestion means the turn is parked inside _can_use_tool
        # waiting for the user — a message typed now IS the answer, and the driver's
        # own state (not the client's choice of frame type) decides that. It must be
        # delivered as one: the C2 queue below only drains when the turn ENDS, which
        # needs this very answer, so enqueueing here deadlocked the session (reply
        # stuck in the queue strip, model blocked, forever — the frozen "Answer
        # needed" failure mode). Every still-pending question of the call gets the
        # text (a multi-question call is answered as a group) in chat framing, so the
        # model reads it as the user's own words rather than a picked option. The
        # question channel is text-only: images follow as an attachment-only prompt
        # once the turn ends, never dropped.
        if text.strip():
            answered = self._qreg.resolve_all(self.session_id, [text], "chat")
            if answered:
                log.info("driver.send_prompt: delivered prompt as the answer to %d pending "
                         "question(s) session=%s", answered, self.session_id)
                if images:
                    self._queue.append(("", images, context, origin))
                    self._emit(ev.QueueUpdate(self.queue_wire()))
                return
        # A pending PERMISSION parks the turn inside _can_use_tool exactly as a question
        # does, and — exactly as with a question — the turn cannot end until it is
        # resolved. Falling through to the C2 queue below therefore deadlocked the
        # session: the prompt waited for a turn end that waited for this permission,
        # while send_prompt's caller was told "sent". Production, 2026-09-09: three
        # writes parked ~1800s (every other call that session finished under 9s), two
        # prompts vanished, and the only exit — interrupt() — denied the parked work
        # generically, so the model retried the same writes and parked again (#1504).
        #
        # Prose can never APPROVE a tool (that is the card's job, and this path never
        # allows anything), but it is unambiguously the user steering, so it resolves
        # every parked prompt as a deny CARRYING the user's words — the same channel
        # _handle_ask_user_question already uses to feed text back to the model. The
        # model reads the instruction mid-turn instead of 30 minutes later.
        # Gated on the park itself, not on the text: an attachment-only message sent at
        # a parked turn is the same deadlock, and "it needs words to count" would leave
        # one instance of the bug standing.
        if self._reg.pending(self.session_id):
            body = text if text.strip() else "(the user sent an attachment)"
            steered = self._reg.deny_all(
                self.session_id, reason=f"{PROMPT_STEER_DENY_PREFIX}\n{body}")
            if steered:
                log.info("driver.send_prompt: steered %d parked permission(s) with the "
                         "user's prompt session=%s", steered, self.session_id)
                # Echo it: the whole failure mode this closes is "I sent a message and
                # nothing happened", so the message must appear in the conversation
                # even though it starts no turn of its own. Images ride the queue and
                # get their own UserMessage when that turn starts, so echoing here
                # would double them.
                if text.strip():
                    # Ours: should the CLI ever echo it as a user prompt, it is not a
                    # prompt typed in the Claude apps (translator._prompt_echo).
                    self._tr.note_sent(text)
                    echo = uuid.uuid4().hex
                    self._emit(ev.UserMessage(turn_id=echo, text=text, src_uuid=echo,
                                              images=None, context=context,
                                              origin=origin))
                if images:
                    self._queue.append(("", images, context, origin))
                    self._emit(ev.QueueUpdate(self.queue_wire()))
                await self._emit_status()
                return
        # C2 — FIFO queue: if a turn is live — a prompt's pump, or a CLI-initiated turn
        # the idle listener is tracking (`_turn_active`) — enqueue
        # (text, images, context) instead of rejecting.
        if self._turn_live():
            self._queue.append((text, images, context, origin))
            log.debug("driver.send_prompt: queued prompt for session=%s, queue_depth=%d",
                      self.session_id, len(self._queue))
            await self._emit_status()
            self._emit(ev.QueueUpdate(self.queue_wire()))
            return
        # C2b — the stream is dead and a recompose is in flight: hold the prompt for
        # the rebuilt driver (_reassign carries the queue over) rather than write it
        # to a CLI nobody can hear. The orchestrator refuses at its own door first
        # ("recovering"); this is the guard for direct callers.
        if self._stream_ended:
            self._queue.append((text, images, context, origin))
            log.warning("driver.send_prompt: SDK stream dead — holding prompt for the "
                        "rebuilt driver session=%s queue_depth=%d",
                        self.session_id, len(self._queue))
            self._emit(ev.QueueUpdate(self.queue_wire()))
            await self._emit_status()
            return
        # C3 — auto-title from the first prompt (first line, max 50 chars).
        if not self._titled:
            self._titled = True
            first_line = text.splitlines()[0] if text else (text or "attachment")
            self._emit(ev.Title(title=first_line[:50], source="prompt"))
        await self._start_turn(text, images, context=context, origin=origin)

    async def _start_turn(self, text: str, images: list[dict] | None = None, *,
                          context: PromptContext | None = None,
                          origin: PromptOrigin | None = None):
        """Echo the user prompt, emit working status, query the SDK, drain.

        ``context`` and ``origin`` are rendered into single-line headers prepended to
        the text that reaches the SDK — here, at the one moment a turn actually starts,
        so a prompt that came off the queue is treated exactly like one that started
        immediately. The emitted UserMessage always carries the original ``text`` plus
        the raw ``context``/``origin`` dicts, so the transcript stays independent of
        what the model sees.

        Only one call may be starting a turn at a time. ``send_prompt`` reads
        ``_turn_live()`` before calling here, but ``_turn_active`` is not set until after
        the ``await`` on ``_stop_listener()`` below, so two prompts delivered together —
        the unarchive "why you're back" seed and the human's own re-prompt — both saw an
        idle driver, both queried the SDK, and both spawned a pump over the one shared
        cursor: ``RuntimeError: anext(): asynchronous generator is already running``.
        The loser of the race queues instead, exactly as it would have had it arrived a
        tick later; the winner's turn end dequeues it."""
        if self._starting_turn or self._rewind_held:
            # A rewind hold (D-9) defers turns the same way; its release dequeues.
            self._queue.append((text, images or [], context, origin))
            log.info("driver.start_turn: %s — queued prompt session=%s queue_depth=%d",
                     "a rewind holds the session" if self._rewind_held
                     else "another turn is starting", self.session_id, len(self._queue))
            await self._emit_status()
            self._emit(ev.QueueUpdate(self.queue_wire()))
            return
        self._starting_turn = True
        try:
            await self._begin_turn(text, images, context=context, origin=origin)
        finally:
            self._starting_turn = False

    async def _begin_turn(self, text: str, images: list[dict] | None = None, *,
                          context: PromptContext | None = None,
                          origin: PromptOrigin | None = None):
        """The body of `_start_turn`, run while it holds the ``_starting_turn`` claim."""
        await self._automation_fence.enter()
        self._automation_terminal_observed = False
        images = images or []
        sdk_text = text
        if context is not None:
            header = render_context_header(context, host=self_host_name())
            # Same header as the last one SENT → omit it: the model already knows,
            # and repeating it would churn the prompt-cache prefix for no gain.
            if header != self._last_context_header:
                sdk_text = f"{header}\n{text}" if text else header
            self._last_context_header = header
        if origin is not None:
            # Deliberately NOT deduped the way the context header is. Origin is a
            # property of THIS prompt, not of the conversation's current state: two
            # consecutive autopilot nudges render an identical marker, and dropping the
            # second would leave that prompt unmarked in the CLI's JSONL — so replay
            # would rebuild it as a human message on the next reload. Prepended outermost
            # (before any context header) to match the strip order in replay.py.
            sdk_text = (f"{render_origin_header(origin)}\n{sdk_text}" if sdk_text
                        else render_origin_header(origin))
        # The prompt's pump takes over the SDK cursor: park the idle listener first
        # (a no-op when this runs INSIDE the listener, dequeuing at a turn's end).
        await self._stop_listener()
        self._cancel_suggest()
        self._last_user_text = text
        self._last_assistant_parts = []
        self._turn_buffer = []
        self._turn_produced_output = False
        self._automation_terminal_observed = False
        # Forget the previous turn's bucket: unlike _last_rate_reset (a timestamp the
        # max(0.0, resets_at - now) clamp neutralises once it's past), a bucket name
        # has no decay — a stale "five_hour" from an old warning would otherwise be
        # replayed onto a LATER turn's 429 that carries no RateLimitEvent of its own.
        self._last_rate_limit_type = None
        self._turn_active = True
        # Idle time belongs to the previous turn, not this turn's stall budget.
        self._last_progress_at = self._clock()
        # Wall-clock start of this turn. The CLI's transcript write LAGS the live
        # stream (MCP fleet boot on resume), so a live attach can see a disk JSONL
        # whose last user entry is the PREVIOUS turn's. replay_window compares the
        # entry's timestamp against this to drop only the turn that actually is in
        # progress — same-host clocks, and the CLI stamps its user entry only AFTER
        # this point (it processes the prompt we are about to send).
        self._turn_started_at = time.time()
        self._turn_first_delta_at = None
        self._last_turn_outcome = "success"
        self._pending_hand_back_reason = None
        await self._emit_status()
        # Build the live UserMessage image refs (url/mime/name only).
        wire_images = [{"url": im["url"], "mime": im["mime"], "name": im.get("name", "")}
                       for im in images]
        user_turn = uuid.uuid4().hex
        self._emit(ev.UserMessage(
            turn_id=user_turn, text=text, src_uuid=user_turn,
            images=wire_images or None, context=context, origin=origin))
        assert self._client is not None  # _start_turn only runs once the client is connected
        # Every text block this prompt sends: the CLI echoes them all, so all are ours.
        sent_texts: list[str] = [sdk_text] if sdk_text else []
        if images:
            content: list[dict] = []
            if sdk_text:
                content.append({"type": "text", "text": sdk_text})
            for im in images:
                with open(im["path"], "rb") as fh:
                    raw = fh.read()
                mime = im["mime"]
                if mime in _IMAGE_MIMES:
                    data = base64.b64encode(raw).decode("ascii")
                    content.append({"type": "image", "source": {
                        "type": "base64", "media_type": mime, "data": data}})
                elif mime == "application/pdf":
                    data = base64.b64encode(raw).decode("ascii")
                    content.append({"type": "document", "source": {
                        "type": "base64", "media_type": "application/pdf", "data": data}})
                elif mime == "application/zip":
                    content.append({"type": "text", "text":
                        f"[Attached: {im.get('name', 'file.zip')} (zip archive, {len(raw)} bytes)]"})
                else:  # text/plain, text/csv, application/json
                    content.append({"type": "text", "text": raw.decode("utf-8", errors="replace")})
            sent_texts = [b["text"] for b in content if b.get("type") == "text"]
            message = {"type": "user",
                       "message": {"role": "user", "content": content},
                       "parent_tool_use_id": None, "session_id": "default"}
            payload: object = _aiter_one(message)
        else:
            payload = sdk_text
        # The CLI echoes this prompt with its transcript uuid (--replay-user-messages,
        # set at every spawn that may receive app prompts): the translator maps it onto
        # `user_turn`, matching the first text block the echo carries — for an
        # attachment-only prompt that is the attachment's text, not the empty prompt.
        self._tr.expect_prompt(user_turn, sent_texts[0] if sent_texts else sdk_text)
        for extra_text in sent_texts[1:]:
            self._tr.note_sent(extra_text)
        try:
            await self._client.query(payload)
        except CLIConnectionError:
            # The SDK transport is already dead, but no reader has been scheduled to
            # notice it yet: `_stream_ended` is set asynchronously, by _drain or the
            # idle listener observing the dead cursor, so every guard in send_prompt
            # still said "live" and the prompt arrived here. Uncaught, this escaped
            # the daemon's RPC as an opaque `DaemonError: CLIConnectionError` at the
            # edge (#1997) and left the turn open with no pump to ever close it — the
            # session sat on "Working" until the stall watchdog swept it.
            #
            # It is the same loss _drain reports one scheduling tick later, so take
            # the same exit: mark the stream dead FIRST (so _end_turn issues no
            # control request and dequeues nothing onto the corpse), settle the turn,
            # then signal ONE process_crash — the orchestrator recomposes the driver
            # and replays this prompt. No log of our own: _on_stream_ended owns the
            # record for a stream death, and a second line would file a duplicate
            # auto-error issue for one incident.
            #
            # Same shape as PR #517, which gave interrupt() this guard after a daemon
            # restart left drivers holding disconnected clients; query() never got it.
            self._stream_ended = True
            await self._end_turn()
            await self._on_stream_ended(mid_turn=True)
            return
        self._pump = asyncio.create_task(self._drain())

    async def _call_sync_back(self) -> None:
        """Run on_sync_back off the event loop; swallow any exception so the
        session/stream is never broken by a sync_back failure."""
        if self._on_sync_back is None:
            return
        try:
            await asyncio.to_thread(self._on_sync_back)
        except Exception:
            log.warning("driver.sync_back failed (non-fatal) session=%s", self.session_id,
                        exc_info=True)

    async def _maybe_signal_recovery(self, code: str, message: str) -> "TurnFailure":
        """Classify a turn-failure surface; if recoverable, emit TurnFailure and notify
        the orchestrator. Returns the classification so the caller can adapt the UI
        surface (e.g. soften a dropped turn). Retry-After comes from the error text,
        falling back to a RateLimitEvent reset observed this turn (resets_at - now)."""
        failure = classify(code, message)
        if not failure.is_recoverable:
            return failure
        retry_after = failure.retry_after
        if retry_after is None and self._last_rate_reset is not None:
            retry_after = max(0.0, float(self._last_rate_reset) - self._clock())
        limit_type = self._last_rate_limit_type if failure.kind == "rate_limit" else None
        await self._signal_recovery(failure, retry_after=retry_after, limit_type=limit_type)
        return failure

    async def _signal_recovery(self, failure: TurnFailure, *, retry_after: float | None = None,
                               limit_type: str | None = None) -> None:
        """Emit ``TurnFailure`` and hand the recoverable failure to the orchestrator —
        the ONE path for both a classified error and the driver's own verdict
        (:meth:`_on_stream_ended`). A crash-class kind is signalled at most once per
        driver: the same loss surfaces twice (the raised error frame, then the EOF
        behind it) and must recompose the session once."""
        if failure.kind in ("process_crash", "stream_lost"):
            if self._crash_signalled:
                return
            self._crash_signalled = True
        self._emit(ev.TurnFailure(
            kind=failure.kind, account=self.account, retry_after=retry_after,
            limit_type=limit_type))
        if limit_type:
            log.info("driver.rate_limit session=%s account=%s bucket=%s retry_after=%s",
                     self.session_id, self.account, limit_type, retry_after)
        if self._on_recoverable_failure is not None:
            try:
                await self._on_recoverable_failure(self.session_id, failure.kind, retry_after)
            except Exception:
                log.warning("driver.on_recoverable_failure failed session=%s",
                            self.session_id, exc_info=True)

    async def _on_stream_ended(self, *, mid_turn: bool,
                               cause: BaseException | None = None) -> None:
        """The SDK cursor ended with nobody closing this driver.

        Two causes, one consequence. The CLI process exited — or (2026-09-16, session
        1375c82f) its stdout reader died: the CLI echoes the whole ``originalFile`` in
        an Edit result, one line over the SDK's ``max_buffer_size`` raises
        "JSON message exceeded maximum buffer size", and the SDK closes its message
        stream while the process lives on. Either way the daemon can still WRITE to
        the CLI but will never READ from it again: no events, no results, no
        permission requests. Left as a warning, that was a black hole — prompts were
        accepted into it for two hours, the CLI parked on unanswerable permission
        asks, and the stall watchdog interrupted every later turn within seconds.

        So: mark the stream dead (no control request, no dequeue, no listener will
        touch it again — the sibling guards read the flag) and signal ONE recovery.
        Mid-turn it is a ``process_crash`` (recompose and replay the cut-off prompt);
        idle it is ``stream_lost`` (recompose, nothing to replay). The orchestrator's
        crash cap bounds a stream that keeps dying.

        This is the ONE record of a stream death. ``cause`` is the SDK's raised error
        frame when the stream ended by raising rather than at a bare EOF; it rides on
        this line (message + traceback) instead of a second log line at the reader,
        which error triage would file as a separate issue for the same incident
        (#1707 beside #2331).
        """
        self._stream_ended = True
        if self._closing:
            return
        reason = f" cause={type(cause).__name__}: {cause}" if cause is not None else ""
        with bind_session(self.session_id):
            log.error("driver.stream_ended: SDK stream ended outside a close session=%s "
                      "mid_turn=%s — recomposing%s", self.session_id, mid_turn, reason,
                      exc_info=cause)
        await self._signal_recovery(
            TurnFailure(kind="process_crash" if mid_turn else "stream_lost"))

    async def emit_error(self, code: str, message: str) -> None:
        """Surface a red error card anchored to the current turn. Used by the
        orchestrator to explain an exhausted auto-recovery (the give-up surface).

        Anchors to _last_turn_id (set on TurnEnd, not cleared by _reset_turn_flags)
        so the give-up card lands in the same transcript row as the Recovering cards,
        even though the translator's _turn_id has already been reset by drain time."""
        self._emit(ev.ErrorEvent(code, message, turn_id=self._last_turn_id or self._turn()))

    async def _drain(self):
        """A prompt turn's pump: consume the SDK cursor up to and including this turn's
        ResultMessage (the CLI closes every turn with one), then settle the turn."""
        assert self._source is not None  # only started after start() built the cursor
        ended = False
        cause: BaseException | None = None
        try:
            while True:
                try:
                    msg = await self._source.next()
                except Exception as exc:
                    # The SDK reports a dead reader as ONE raised error frame, after
                    # which the cursor is at EOF for good (a generator that raised is
                    # finished). Surface the real cause on the turn, then treat it as
                    # the stream ending: this turn can never complete. No log of our
                    # own: _on_stream_ended records this death, with `cause` (#1707).
                    await self._surface_drain_error(exc)
                    ended, cause = True, exc
                    break
                if msg is _EOF:
                    ended = True
                    break
                await self._handle_msg(msg)
                if isinstance(msg, ResultMessage):
                    break
        except Exception as exc:
            log.exception("driver.drain session=%s", self.session_id)
            await self._surface_drain_error(exc)
        finally:
            if ended and not self._closing:
                # BEFORE settling: _end_turn must issue no control request against the
                # dead reader and must not dequeue a prompt onto it.
                self._stream_ended = True
            await self._end_turn()
            if ended:
                await self._on_stream_ended(mid_turn=True, cause=cause)

    async def _handle_msg(self, msg) -> None:
        """Route ONE SDK message through the translator and the per-event side effects.
        Shared by the prompt pump and the idle listener — one turn semantics."""
        if isinstance(msg, TaskStartedMessage):
            self._automation_tasks.add(msg.task_id)
            if msg.tool_use_id:
                self._automation_task_tools[msg.task_id] = msg.tool_use_id
        elif isinstance(msg, (TaskUpdatedMessage, TaskNotificationMessage)):
            if msg.status in TERMINAL_TASK_STATUSES:
                self._automation_tasks.discard(msg.task_id)
                tool_id = self._automation_task_tools.pop(msg.task_id, None)
                tool_id = tool_id or getattr(msg, "tool_use_id", None)
                if tool_id:
                    self._automation_background_tools.discard(tool_id)
        if isinstance(msg, SystemMessage) and msg.subtype == "init":
            await self._report_fast_mode_state(msg.data)
        if isinstance(msg, ResultMessage):
            self._automation_terminal_observed = True
        if isinstance(msg, AssistantMessage) and msg.parent_tool_use_id is None:
            # Recorded from the CONSOLIDATED message, not from a stream delta: the
            # partial-message events carry their own uuids, and only this one matches
            # the transcript entry the flush wait looks for (#1012).
            src = getattr(msg, "uuid", None)
            if isinstance(src, str) and src:
                self._last_assistant_uuid = src
        for e in self._tr.feed(msg):
            if isinstance(e, ev.ToolCall) and (
                e.name in _AGENT_TOOLS or _is_background_launch(e.name, e.input)
            ):
                self._automation_background_tools.add(e.tool_id)
            if isinstance(e, ev.RateLimit):
                # Internal: stash the reset for retry timing; don't forward.
                self._last_rate_limit_type = e.rate_limit_type
                if e.resets_at is not None:
                    self._last_rate_reset = e.resets_at
                continue
            if isinstance(e, ev.ApiRetry):
                # Internal: count as progress so the stall watchdog leaves a
                # 529-backoff turn alone; flip the retrying flag on transition.
                self._note_progress(e)
                if not self._retrying:
                    self._retrying = True
                    await self._emit_status()
                continue   # internal — do not forward to the client
            # Any real (non-retry) event resumes the turn; clear the flag.
            if self._retrying:
                self._retrying = False
                await self._emit_status()
            if isinstance(e, ev.Condensing):
                await self._consume_condensing(e)
                continue
            if isinstance(e, ev.HandBackRequested):
                # Internal (#2647): park the ask and re-derive status NOW, so the
                # orchestrator persists and pushes it beside `in_progress` instead
                # of waiting for a turn end that a still-working session may not
                # reach for a long time. The TurnEnd latch below remains the
                # authority on the final status.
                self._pending_hand_back_reason = e.reason
                await self._emit_status()
                continue
            # Genuine assistant output proves compaction is over. The clean
            # signal is the SDK's compact_boundary (a Condensing(active=False),
            # handled above), but it does not always arrive before the
            # post-compaction reply streams. Since derive_status ranks
            # 'condensing' ABOVE 'turn_active', a lingering flag pins the status
            # to "Condensing…" while real text streams in. Clear it on the first
            # content event — exactly as _retrying is cleared by any real event.
            if self._condensing and isinstance(e, (ev.TextDelta, ev.ThinkingDelta, ev.ToolCall, ev.ToolResult)):
                await self._consume_condensing(ev.Condensing(active=False))
            if isinstance(e, ev.TextDelta):
                self._last_assistant_parts.append(e.text)
                if is_assistant_kind(self.kind) and self._turn_first_delta_at is None:
                    self._turn_first_delta_at = time.time()
                    if self._turn_started_at is not None:
                        assistant_ttft_ms.observe(
                            (self._turn_first_delta_at - self._turn_started_at) * 1000)
            elif isinstance(e, ev.TurnEnd):
                self._last_turn_outcome = e.outcome
                self._last_turn_id = e.turn_id
                if e.pr_resolution is not None:
                    # Intentionally sticky: set-only; first-write-wins is enforced
                    # downstream by the rec.pr_resolution is None guard in _persist_status.
                    # The source is latched INSIDE this branch so it has exactly the
                    # same stickiness — an unconditional assignment would let a later
                    # resolution-free turn wipe "tool" back to None, and the
                    # orchestrator's `or "marker"` default would then file a tool call
                    # as a marker.
                    self._last_pr_resolution = e.pr_resolution
                    self._last_pr_resolution_source = e.pr_resolution_source
                    # Latched in the same branch for the same reason as the source:
                    # the note explains THIS resolution, so the two must never be
                    # able to come from different turns.
                    self._last_pr_resolution_note = e.pr_resolution_note
                self._last_hand_back_reason = (
                    e.hand_back_reason if e.outcome == "hand_back" else None)
                # The latched reason takes over from the mid-turn slot (#2647).
                self._pending_hand_back_reason = None
                self._latch_model_request(e)
            elif isinstance(e, ev.ErrorEvent):
                failure = await self._maybe_signal_recovery(
                    e.code, e.raw_message or e.message)
                soft = _SOFT_RECOVERY_MSGS.get(failure.kind)
                if soft is not None:
                    # Self-healing recovery is in flight (signalled above): an
                    # auto-resend for a dropped turn, a relaunch on fresh
                    # credentials for auth_stale. Show a soft "recovering" notice
                    # instead of the alarming red error; the orchestrator pauses
                    # with a red surface only if its retry cap is hit.
                    self._note_progress(e)
                    self._emit(ev.Recovering(turn_id=e.turn_id, message=soft))
                    continue
            if isinstance(e, (ev.SubAgentStarted, ev.SubAgentEnded)):
                if isinstance(e, ev.SubAgentStarted):
                    self._subagent_tasks[e.parent_tool_use_id] = e.task_id
                else:
                    self._subagent_tasks.pop(e.parent_tool_use_id, None)
                if self._on_sub_agents_changed is not None:
                    try:
                        self._on_sub_agents_changed(self.session_id)
                    except Exception:  # noqa: BLE001 - a summary refresh must never break the pump
                        log.debug("driver.on_sub_agents_changed failed session=%s",
                                  self.session_id, exc_info=True)
            if isinstance(e, ev.ToolResult) and self._sandbox_gate is not None:
                # Every finished call has a result — also one the permission flow denied
                # after our PreToolUse hook admitted it (no PostToolUse then).
                self._sandbox_gate.done(e.tool_id)
            if isinstance(e, (ev.BackgroundTaskStarted, ev.BackgroundTaskEnded)):
                # A foreground Bash is a local_bash task too; only backgrounded work is a
                # snapshot change, so only it registers and fires the refresh.
                changed = self._note_background(e)
                if changed and self._on_background_work_changed is not None:
                    try:
                        self._on_background_work_changed(self.session_id)
                    except Exception:  # noqa: BLE001 - a snapshot refresh must never break the pump
                        log.debug("driver.on_background_work_changed failed session=%s",
                                  self.session_id, exc_info=True)
            if isinstance(e, ev.TurnAnchor) and self._on_turn_anchor is not None:
                try:
                    self._on_turn_anchor(self.session_id, e.turn_id, e.uuid)
                except Exception:  # noqa: BLE001 - recording an anchor must never break the pump
                    log.debug("driver.on_turn_anchor failed session=%s", self.session_id,
                              exc_info=True)
            if isinstance(e, ev.UserPromptUuid) and self._on_prompt_uuid is not None:
                try:
                    self._on_prompt_uuid(self.session_id, e.turn_id, e.uuid)
                except Exception:  # noqa: BLE001 - recording a uuid must never break the pump
                    log.debug("driver.on_prompt_uuid failed session=%s", self.session_id,
                              exc_info=True)
            if isinstance(e, (ev.TextDelta, ev.ToolCall, ev.ToolResult)):
                self._turn_produced_output = True
            self._note_progress(e)
            self._emit(e)
            if isinstance(e, ev.ToolResult) and e.tool_id in self._answered_elsewhere:
                self._settle_answered_elsewhere(e)
            if isinstance(e, ev.ToolCall) and e.kind is ev.ToolKind.MCP:
                self._note_mcp_tool_call(e)
            elif isinstance(e, ev.ToolResult) and e.tool_id in self._mcp_tool_calls:
                await self._observe_mcp_result(e)
        if self._engine_session_id is None and self._tr.session_id:
            self._engine_session_id = self._tr.session_id
            if self._on_session_id is not None:
                try:
                    await self._on_session_id(self.session_id, self._engine_session_id)
                except Exception:
                    log.exception("driver.on_session_id session=%s", self.session_id)

    async def _surface_drain_error(self, exc: BaseException) -> None:
        """Surface a stream failure to the UI as the real cause, not a generic
        placeholder (e.g. a dead token or a closed subprocess is exactly what the user
        needs to act on; redaction scrubs any secret-shaped substrings downstream), mark
        the turn failed and signal recovery."""
        self._automation_terminal_observed = False
        detail = str(exc).strip() or "no detail"
        full = f"{type(exc).__name__}: {detail}"
        self._emit(ev.ErrorEvent(
            "driver_error", full[:500], turn_id=self._turn()))
        self._last_turn_outcome = "failed"
        await self._maybe_signal_recovery("driver_error", full)

    async def _end_turn(self) -> None:
        """Settle a turn that just closed (prompt or CLI-initiated alike): sync back,
        clear turn flags, then either dequeue the next prompt or go idle — status
        refresh, suggestions, and the listener back on the cursor."""
        if self._sandbox_gate is not None:
            self._sandbox_gate.end_turn()   # no foreground call outlives its turn
        # Capture any token rotation the SDK performed during this turn.
        await self._call_sync_back()
        # Before any turn-scoped flag is cleared below (either branch): this turn
        # is settling right now, whether or not another is queued right behind it.
        if is_assistant_kind(self.kind) and self._turn_started_at is not None:
            assistant_turn_ms.observe((time.time() - self._turn_started_at) * 1000)
        # Clear every turn-scoped flag so none outlives the turn that set it.
        self._reset_turn_flags()
        # Nothing queued: settle to idle. The dequeue below is deliberately NOT an
        # `else` — see its comment. A dead stream settles too, whatever is queued:
        # those prompts are held for the rebuilt driver (_reassign carries them).
        # A rewind hold (D-9) counts as an empty queue: a CLI-initiated turn ending
        # inside one settles here, and the hold's release dequeues in FIFO order.
        # Dequeuing now would hand the head to `_start_turn`, which re-queues it at
        # the tail under the hold while `_turn_active` stays set — stranding it.
        # `deferred` is read ONCE, before any await: the hold can be released during
        # the settle awaits below, and its release then owns the drain — dequeuing
        # here as well would start a second pump on the one SDK cursor.
        deferred = self._rewind_held
        settled = not self._queue or self._stream_ended or deferred
        if settled:
            self._turn_active = False
            self._turn_started_at = None
            self._turn_buffer = []
            self._turns_completed += 1
            # Turn settled — refresh the exact context-window readout. Not on a dead
            # stream: it is a control request the CLI's reader will never answer, so
            # it sat on the SDK's 60 s timeout — a zombie pump the stall watchdog then
            # "interrupted" (2026-09-16).
            if not self._stream_ended:
                await self._emit_context_usage()
                await self._poll_mcp_status()
            await self._emit_status()
        # If queued prompts remain, pop the front and start the next turn. Re-checked
        # AFTER the idle bookkeeping above because `_turn_live()` is `drain_alive or
        # _turn_active`, and `drain_alive` stays true while THIS pump settles: a
        # prompt delivered during those two awaits is therefore QUEUED by send_prompt
        # rather than started, and only this drain would ever pop it — a check-then-
        # await lost wakeup that stranded the message in the queue strip forever, over
        # a "Ready" header (CI, PR #1480: the first typed prompt now lands exactly
        # here, because turn one runs at spawn instead of at the first attach).
        # Nothing below this check awaits, so the pump task completes without
        # reopening the window.
        if self._stream_ended:
            return   # nothing to dequeue onto, nothing to listen to
        if deferred:
            # Backstop: the post-settle check below already catches a release mid-settle.
            # The rewind hold's release drains the queue; no suggestions for a turn
            # the user is about to rewind past. The listener guards itself against a
            # pump the release may already have started.
            self._start_listener()
            return
        if settled and (self._turn_active or self._starting_turn):
            # Another path started a turn during the settle awaits (a hold taken and
            # released meanwhile, or a prompt that found the driver idle): it owns
            # the cursor and the queue now.
            return
        if self._queue and not self._rewind_held:
            next_text, next_images, next_context, next_origin = self._queue.pop(0)
            log.debug("driver.drain: dequeuing next prompt for session=%s, remaining=%d",
                      self.session_id, len(self._queue))
            self._emit(ev.QueueUpdate(self.queue_wire()))
            await self._start_turn(next_text, next_images, context=next_context,
                                   origin=next_origin)
            return
        self._maybe_start_suggestions()
        self._start_listener()

    # ---- idle listener: the SDK cursor is never left unread -----------------------
    def _start_listener(self) -> None:
        if self._closing or self._source is None or self._stream_ended:
            return
        if self._listener is not None and not self._listener.done():
            return
        pump = self._pump
        if pump is not None and not pump.done() and pump is not asyncio.current_task():
            return   # a prompt's pump owns the cursor (a pump settling ITS turn is done with it)
        self._listener = asyncio.create_task(
            self._idle_listen(), name=f"driver-idle-listen:{self.session_id}")

    async def _stop_listener(self) -> None:
        """Park the idle listener so a prompt's pump can take the cursor. Cancel-safe:
        a message in flight at the cancel stays in the shared cursor (_MessageSource).
        From INSIDE the listener (a turn's end dequeuing a prompt) just unregister it —
        its loop exits once the current step returns."""
        task, self._listener = self._listener, None
        if task is None or task.done() or task is asyncio.current_task():
            return
        # Only the LISTENER's cancellation may be swallowed here; ours (a close racing
        # the drain) has to keep unwinding — see server.aio.cancel_and_reap (#1164).
        await cancel_and_reap(task, phase=f"driver.idle-listener:{self.session_id}")

    async def _open_autonomous_turn(self) -> None:
        """The CLI started a turn on its own — a background task's <task-notification>
        it injected as a user message, the model continuing. Track it like a prompt turn
        (status, stall watchdog, attach snapshot) so the dashboard shows the work and
        the turn's own ResultMessage — not the next prompt's — closes it."""
        self._cancel_suggest()
        self._last_user_text = ""      # nothing of ours to resend if it drops
        self._last_assistant_parts = []
        self._turn_buffer = []
        self._turn_produced_output = False
        self._automation_terminal_observed = False
        # Forget the previous turn's bucket: unlike _last_rate_reset (a timestamp the
        # max(0.0, resets_at - now) clamp neutralises once it's past), a bucket name
        # has no decay — a stale "five_hour" from an old warning would otherwise be
        # replayed onto a LATER turn's 429 that carries no RateLimitEvent of its own.
        self._last_rate_limit_type = None
        self._turn_active = True
        self._last_progress_at = self._clock()
        self._turn_started_at = time.time()
        self._turn_first_delta_at = None
        self._last_turn_outcome = "success"
        log.info("driver.autonomous_turn: CLI-initiated turn session=%s", self.session_id)
        await self._emit_status()

    async def _idle_listen(self) -> None:
        assert self._source is not None
        me = asyncio.current_task()
        try:
            while self._listener is me:
                try:
                    msg = await self._source.next()
                except Exception as exc:
                    # The other way the cursor ends: a RAISED error frame (the CLI
                    # exited between turns — "Command failed with exit code 1" — or its
                    # reader died on an oversized line), after which the generator is
                    # finished for good. It used to fall to the catch-all below, which
                    # logged and returned without marking the stream dead or
                    # signalling recovery: the pre-#1895 black hole again (#1885).
                    # Same exit as the EOF branch, surfacing the cause on an open
                    # autonomous turn first, as _drain does for a prompt turn.
                    if self._closing:
                        return
                    self._stream_ended = True
                    if self._turn_active:
                        await self._surface_drain_error(exc)
                        await self._end_turn()
                    await self._on_stream_ended(mid_turn=False, cause=exc)
                    return
                if msg is _EOF:
                    if self._closing:
                        return
                    # No log of our own: _on_stream_ended owns the record for a stream
                    # death, and reports this same end at ERROR with mid_turn=False and
                    # the recompose it is about to do. The warning that used to sit here
                    # was all the pre-#1895 code could do about an idle EOF; left in
                    # alongside the handler it reported one incident twice, and error
                    # triage — which fingerprints the normalized message — filed the
                    # pair as two auto-error issues (#1943). The mid-turn EOF in _drain
                    # already delegates the same way.
                    await self._on_stream_ended(mid_turn=False)
                    return
                # Only a turn's own frames open a turn. Bookkeeping frames (SessionStart
                # hook lifecycle right after connect, task notices) are fed through
                # without one — a turn opened on those never gets its ResultMessage and
                # every prompt queues behind it (see sdk_contract.TURN_MESSAGES).
                if not self._turn_active and is_turn_message(msg):
                    await self._open_autonomous_turn()
                await self._handle_msg(msg)
                if isinstance(msg, ResultMessage):
                    await self._end_turn()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("driver.idle_listen session=%s", self.session_id)
            if self._turn_active:
                await self._surface_drain_error(exc)
                await self._end_turn()
        finally:
            if self._listener is me:
                self._listener = None

    def queued(self) -> list[str]:
        """Return a snapshot of the queued prompt texts."""
        return [t for t, _, _, _ in self._queue]

    def queue_wire(self) -> list[dict]:
        """Structured queue snapshot: text + image refs per queued prompt."""
        return [
            {"text": t,
             "images": [{"url": im["url"], "mime": im["mime"], "name": im.get("name", "")}
                        for im in imgs]}
            for t, imgs, _, _ in self._queue
        ]

    async def cancel_queued(self, index: int) -> bool:
        """Cancel a queued prompt by index. Returns True if removed, False if index invalid."""
        if index < 0 or index >= len(self._queue):
            return False
        self._queue.pop(index)
        self._emit(ev.QueueUpdate(self.queue_wire()))
        await self._emit_status()
        return True

    async def send_queued_now(self, index: int) -> bool:
        """Interrupt-and-post for a prompt that is ALREADY queued: move it to the queue
        head and stop the live turn, so it runs next with its own images, context and
        origin. The rest of the queue keeps its order. False (nothing changed) when the
        index is stale."""
        if index < 0 or index >= len(self._queue):
            return False
        # Head first, interrupt second — the same ordering ``send_prompt(interrupt=True)``
        # relies on: whatever drains the queue after the interrupt must find it there.
        self._queue.insert(0, self._queue.pop(index))
        if self._turn_live():
            log.info("driver.send_queued_now: interrupt-and-post session=%s queue_depth=%d",
                     self.session_id, len(self._queue))
            await self.interrupt(keep_queue=True)
            return True
        # No turn to stop: a rewind hold or a dead stream is holding the queue, and its
        # release (or the rebuilt driver) drains it from the new head.
        self._emit(ev.QueueUpdate(self.queue_wire()))
        await self._emit_status()
        return True

    def _buffer_event(self, e) -> None:
        """Append e to the in-progress-turn buffer, coalescing consecutive same-block
        text/thinking deltas into one accumulated event (bounded by content, not count)."""
        if isinstance(e, (ev.TextDelta, ev.ThinkingDelta)) and self._turn_buffer:
            last = self._turn_buffer[-1]
            if (type(last) is type(e) and last.turn_id == e.turn_id
                    and last.src_uuid == e.src_uuid
                    and last.parent_tool_use_id == e.parent_tool_use_id):
                self._turn_buffer[-1] = dataclasses.replace(last, text=last.text + e.text)
                return
        self._turn_buffer.append(e)

    def _emit(self, e) -> None:
        """Fan an event out to every subscriber and (if transcript content) the buffer.
        Replaces the old single-queue put; put_nowait on unbounded subscriber queues
        never blocks, so this is synchronous."""
        if isinstance(e, _TURN_CONTENT):
            self._buffer_event(e)
        for q in self._subscribers:
            q.put_nowait(e)

    def emit(self, e) -> None:
        """Public out-of-band emit for the orchestrator (e.g. a user rename → Title).
        Delegates to the broadcast path so external callers never touch internals."""
        self._emit(e)

    @property
    def has_subscribers(self) -> bool:
        """True while any client holds an open stream on this driver — i.e. an
        emitted non-buffered event (a watch Notice) would actually be heard."""
        return bool(self._subscribers)

    @property
    def turn_active(self) -> bool:
        return self._turn_active

    @property
    def stream_ended(self) -> bool:
        """True once the SDK stream ended outside a close: this driver can no longer
        hear its CLI and is being recomposed. The orchestrator's ``send_prompt``
        refuses ("recovering") while it is set."""
        return self._stream_ended

    @property
    def turn_started_at(self) -> float | None:
        """Epoch seconds of the in-progress turn's start, or None when idle."""
        return self._turn_started_at

    def _latch_model_request(self, e) -> None:
        """Latch a self-directed model request from a completed turn.

        Stamped with the turn id so the orchestrator can consume each request exactly
        once. Set-only: a turn carrying no request leaves the previous value alone,
        matching _last_pr_resolution's stickiness.
        """
        if e.model_request is not None:
            self._last_model_request = {"turn_id": e.turn_id, **e.model_request}

    @property
    def last_model_request(self) -> dict | None:
        """The most recent ``<!-- viberpit:model=… -->`` request, or None.
        ``{"turn_id", "model", "reason"}``."""
        return self._last_model_request

    @property
    def last_pr_resolution(self) -> str | None:
        """Resolution token from the most recent ``mark_no_pr`` call or
        ``<!-- viberpit:no-pr -->`` marker, or ``None`` if no completed turn has
        carried one yet."""
        return self._last_pr_resolution

    @property
    def last_pr_resolution_source(self) -> str | None:
        """How ``last_pr_resolution`` arrived — ``"tool"`` (a ``mark_no_pr`` call) or
        ``"marker"`` — or ``None`` if no completed turn has carried a resolution yet.

        Latched together with ``last_pr_resolution`` and therefore exactly as sticky:
        a turn with no resolution leaves both alone, so the pair can never disagree."""
        return self._last_pr_resolution_source

    @property
    def last_pr_resolution_note(self) -> str | None:
        """The ``note`` the ``mark_no_pr`` call gave for ``last_pr_resolution``, or
        ``None`` (no note, or the marker path, which carries no argument).

        Latched with the resolution and therefore exactly as sticky. Persisted by
        ``_persist_status`` as ``sessions.pr_resolution_note``: it is the session's
        own one-line account of why it finished without a PR, and the Backlog Runner
        reads it back by session id to settle an ended investigation (spec
        2026-09-18 §5)."""
        return self._last_pr_resolution_note

    @property
    def last_hand_back_reason(self) -> str | None:
        """The reason the most recent turn gave ``hand_back`` (tool or marker), or
        ``None`` if that turn did not hand back. Read by ``_persist_status`` when it
        writes ``waiting_question``."""
        return self._last_hand_back_reason

    @property
    def pending_hand_back_reason(self) -> str | None:
        """The reason of a ``hand_back`` call made in the turn that is STILL RUNNING
        (#2647), or ``None``. Read by ``_persist_status`` beside a mid-turn status;
        ``last_hand_back_reason`` takes over once the turn ends."""
        return self._pending_hand_back_reason

    async def signal_message_prose(self, stem: str, *, timeout: float = 2.0) -> str | None:
        """The prose of the top-level message that carried this turn's ``stem``
        signal call (``"hand_back"``), or None if the translator never reads one.

        Called from the in-process MCP handler of that very call. The SDK queues the
        message's stream events and its consolidated AssistantMessage BEFORE it
        spawns the handler (``query.py:_read_messages``), but this driver's consumer
        may not have processed them yet — so wait for the translator to have recorded
        the signal from the tool-use block, then read that message's text. Never
        returns an earlier message's prose: without the signal the answer is
        "unknown", and the handler says nothing rather than guessing.
        """
        deadline = time.monotonic() + timeout
        while not self._tr.has_signal(stem):
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.02)
        return self._tr.message_prose()

    def open_stream(self) -> DriverStream:
        """Open an attach stream ATOMICALLY — no await anywhere in this method,
        so no event (and no turn settle) can slip between snapshotting the
        in-progress turn, registering the live queue, and capturing the turn
        flags (single asyncio thread). Snapshot = the past; the queue = strictly
        the future; turn_active/turn_started_at = the same instant as both."""
        snapshot = list(self._turn_buffer)
        # Re-emit the latest suggestions to every new subscriber. Suggestions are
        # current-state (like Status), not buffered turn content, and are produced by a
        # fire-and-forget task that can fire before OR after a subscriber attaches — so a
        # late/reconnecting viewer (or an idle-attach seed that raced the subscribe) would
        # otherwise never see them. Delivering from the cached snapshot is idempotent: the
        # producing _emit either already ran (cache set, no live copy for THIS subscriber)
        # or runs later (live copy) — never both for one subscriber.
        if self._last_suggestions:
            snapshot.append(ev.Suggestions(
                self.session_id, self._last_turn_id, list(self._last_suggestions)))
        q: asyncio.Queue = asyncio.Queue()
        self._subscribers.add(q)
        return DriverStream(self, snapshot, q, self._turn_active, self._turn_started_at)

    async def events(self):
        """Single-shot subscribe: thin delegate over open_stream() — ONE
        implementation of the snapshot+queue semantics (used by the daemon-side
        RPC pump; the WS bridge calls open_stream() directly so it can pin the
        turn flags to the same instant as the snapshot).

        The explicit close() matters: ``async for`` does NOT aclose its inner
        generator when THIS generator is closed, so without it the subscriber
        queue would linger in _subscribers until GC finalizes the inner
        generator — a deferred leak. close() is idempotent alongside the inner
        finally's own discard."""
        stream = self.open_stream()
        try:
            async for e in stream.events():
                yield e
        finally:
            stream.close()

    def _cancel_suggest(self) -> None:
        if self._suggest_task is not None and not self._suggest_task.done():
            self._suggest_task.cancel()

    def _maybe_start_suggestions(self) -> None:
        """Fire-and-forget suggestion generation once the session is idle. Best-effort.

        Gated so no tokens are spent generating suggestions nobody will read:
        - no attached viewer → skip (headless/automation sessions never render them);
        - Copilot sessions → skip (third-party model; Haiku suggestions are meaningless,
          mirroring the detached-path guard in orchestrator.latest_suggestions).
        The on-demand sparkle (generate_suggestions_now) bypasses both — an explicit
        human request always generates.
        """
        if not self._subscribers:
            return
        if self._suggester is None:
            return
        if _provider_of(self.account) == _copilot_mod.PROVIDER:
            return
        sig = self._dash_signals()
        if sig.pending_permission or sig.pending_question:
            return
        user = self._last_user_text[:500]
        assistant = "".join(self._last_assistant_parts)[-1500:]
        context = f"User: {user}\n\nAssistant: {assistant}"
        self._cancel_suggest()
        self._suggest_task = asyncio.create_task(self._run_suggestions(context, self._last_turn_id))

    async def _run_suggestions(self, context: str, turn_id: str) -> None:
        # Skip the LLM round-trip when the context is byte-identical to the last
        # generation (e.g. a no-op turn, or a re-attach seeding the same tail): the
        # suggestions would be identical, and _last_suggestions is already replayed to
        # new subscribers by open_stream(). Mirrors the mtime-keyed cache the detached
        # path uses in orchestrator.latest_suggestions.
        sig = hashlib.sha1(context.encode("utf-8", "surrogatepass")).hexdigest()
        if sig == self._last_suggest_sig:
            return
        items = await self._suggester.generate(self.cwd, self.config_dir, context, self.account)
        # Record the signature only once generation actually ran to completion (a
        # cancelled task never reaches here), so a genuinely new context still refreshes.
        self._last_suggest_sig = sig
        log.info("suggestions session=%s turn=%s n=%d", self.session_id, turn_id, len(items))
        if items:
            self._last_suggestions = items
            self._emit(ev.Suggestions(self.session_id, turn_id, items))

    async def generate_suggestions_now(self) -> list[str]:
        """Generate next-prompt suggestions on demand (synchronously awaited).

        Unlike _maybe_start_suggestions (fire-and-forget at turn boundary), this is
        the sparkle's on-demand path: it ALWAYS asks the LLM fresh from the current
        in-memory turn context and returns the items to the caller. Best-effort —
        returns [] when no suggester is configured or generation yields nothing.
        Caches the result into _last_suggestions and broadcasts a Suggestions event
        so any attached viewers' dropdowns refresh too.
        """
        if self._suggester is None:
            return []
        user = self._last_user_text[:500]
        assistant = "".join(self._last_assistant_parts)[-1500:]
        context = f"User: {user}\n\nAssistant: {assistant}"
        items = await self._suggester.generate(self.cwd, self.config_dir, context, self.account)
        if items:
            self._last_suggestions = items
            self._emit(
                ev.Suggestions(self.session_id, self._last_turn_id or "on-demand", items)
            )
        return list(items or [])

    def seed_idle_suggestions(self, user_text: str, assistant_text: str) -> None:
        """Generate suggestions for a session resumed into an idle state.

        Unlike _maybe_start_suggestions (fired at turn completion from in-memory
        context), this seeds context from the replayed transcript. Runs at most once
        per driver and only while no live turn has produced context, so repeated WS
        attaches don't regenerate; a later real turn still refreshes via drain().
        Best-effort and gated (no permission/question pending) inside
        _maybe_start_suggestions.
        """
        if self._suggester is None or self._idle_seeded:
            return
        if self._turn_active or self._last_assistant_parts:
            return
        if not (user_text.strip() or assistant_text.strip()):
            return
        self._idle_seeded = True
        self._last_user_text = user_text
        self._last_assistant_parts = [assistant_text]
        if not self._last_turn_id:
            self._last_turn_id = "resumed"
        self._maybe_start_suggestions()

    async def interrupt(self, *, keep_queue: bool = False):
        """Stop the live turn. A Stop abandons every queued prompt; ``keep_queue``
        (interrupt-and-post) leaves the queue for the settling turn to drain."""
        self._reg.deny_all(self.session_id)
        self._qreg.deny_all(self.session_id)
        if self._sandbox_gate is not None:
            self._sandbox_gate.end_turn()
        if not keep_queue:
            self._queue.clear()
        self._cancel_suggest()
        # A dead stream answers no control request; the CLI is being replaced anyway.
        if self._client and not self._stream_ended:
            try:
                await self._client.interrupt()
            except CLIConnectionError:
                # Client disconnected (e.g. after daemon restart mid-turn). The CLI is
                # already dead, so interrupt is unnecessary — proceed to recovery.
                pass
        self._turn_active = False
        self._turn_started_at = None
        # Clear turn-scoped flags BEFORE deriving the post-interrupt status. Without
        # this, _condensing stays True and (outranking turn_active in derive_status)
        # re-persists 'condensing' — the interrupt would visibly do nothing to the pill.
        was_condensing = self._condensing
        self._reset_turn_flags()
        if was_condensing:
            # Forward an inactive boundary so an open session view clears its progress
            # overlay (mirrors _consume_condensing); the normal boundary never arrives.
            self._emit(ev.Condensing(active=False))
        self._emit(ev.QueueUpdate(self.queue_wire()))
        await self._emit_status()

    def subagent_task_id(self, tool_use_id: str) -> str | None:
        """CLI task id of a live Task sub-agent, or None once it ended / never started."""
        return self._subagent_tasks.get(tool_use_id)

    def subagent_tool_use_id(self, task_id: str) -> str | None:
        """Reverse lookup: the spawning Task tool-use id for a live task id."""
        for tuid, tid in self._subagent_tasks.items():
            if tid == task_id:
                return tuid
        return None

    async def stop_subagent(self, tool_use_id: str) -> str | None:
        """Stop ONE running task — a Task sub-agent or a backgrounded shell/Monitor (#2635) —
        via the SDK's stop_task control request.
        Returns the task id it stopped, or None when the sub-agent is not running
        (unknown id, already ended, or no live client). The map entry is NOT dropped
        here: it is dropped by `_handle_msg` on ANY SubAgentEnded — in the kill
        sequence that is the earlier task_updated(killed), not the notification — so
        a stop that the CLI rejected leaves the sub-agent visibly running rather than
        silently gone."""
        task_id = self.subagent_task_id(tool_use_id)
        if task_id is None or self._client is None:
            return None
        log.info("driver.stop_subagent session=%s tool_use_id=%s task_id=%s",
                 self.session_id, tool_use_id, task_id)
        await self._client.stop_task(task_id)
        return task_id

    async def set_permission_mode(self, mode: str):
        # Plan mode is a temporary overlay. A REST (`POST /sessions/{id}/permission-mode`), WS
        # or assistant `set_permission_mode` caller turns it OFF by sending the
        # 'default' sentinel; treat that as "return to the mode the session had
        # before plan" rather than the SDK 'default' engine, which
        # PermissionRegistry.request reads as "prompt on every dangerous tool" —
        # silently dropping a full-auto session into constant approvals.
        if mode == "plan" and self.mode != "plan":
            self._pre_plan_mode = self.mode
        elif mode == "default" and self.mode == "plan":
            mode = self._pre_plan_mode or "default"
            self._pre_plan_mode = None
        self.mode = mode
        if self._client:
            await self._client.set_permission_mode(to_sdk_permission_mode(mode))

    async def set_model(
        self, model: str | None, *, effort: str | None | _EffortUnchanged = EFFORT_UNCHANGED,
    ) -> None:
        """Switch the CLI's model; with ``effort``, also change its effort LIVE (D-14).

        The effort is a flag-layer write (``apply_flag_settings {effortLevel}``), not a
        spawn option, so it lands on the running process at once: the CLI reads it for
        its NEXT model request. Mid-turn that is the next step of the running turn; the
        request already in flight is untouched, and nothing is interrupted. ``None``
        clears it back to the model's default. A level the live model does not list is
        refused (``SETTINGS_INVALID``) before anything is sent — the CLI itself accepts
        any string.

        Order: validate, then switch the model, then write the effort — so a bad level
        never leaves the CLI on a model the caller's record does not have. A failed
        effort write after the switch raises ``SettingsError``; the model DID switch.
        A CLI whose stream has ended gets no write at all: the switch is the record's,
        applied at the next spawn, and the effort raises ``SETTINGS_UNAVAILABLE``. With
        the ``VIBERPIT_FLAG_SETTINGS_ENABLED`` kill switch off the effort is ignored,
        as before D-14."""
        live_effort = not isinstance(effort, _EffortUnchanged) and flag_settings_enabled()
        if live_effort:
            await self.check_effort(model, effort)  # type: ignore[arg-type]
        if self._client and not self._stream_ended:
            await self._client.set_model(model)
        if live_effort:
            await self.apply_flag_settings({EFFORT_KEY: effort})

    async def set_effort(self, effort: str | None, *, model: str | None = None) -> None:
        """Change ONLY the live effort (D-14): validate it against *model* (the
        session's current choice, used for nothing else), then
        ``apply_flag_settings {effortLevel}``. Never touches the model — unlike
        ``set_model``, whose ``client.set_model(None)`` resets the CLI to its default
        model, which may be a gated one the session was never moved onto. A dead stream
        raises ``SETTINGS_UNAVAILABLE`` (the caller keeps the effort for the next
        spawn); with the ``VIBERPIT_FLAG_SETTINGS_ENABLED`` kill switch off it is a
        no-op, as the effort half of ``set_model`` is."""
        if not flag_settings_enabled():
            return
        await self.check_effort(model, effort)
        await self.apply_flag_settings({EFFORT_KEY: effort})

    async def check_effort(self, model: str | None, effort: str | None) -> None:
        """Refuse (``SETTINGS_INVALID``) an effort the live *model* does not list. ``None``
        (the model default) and an unknown list pass: the CLI accepts any string, so this
        is the only check there is. Sends nothing."""
        if effort is None:
            return
        levels = effort_levels(await self.server_info(), model)
        if levels is not None and effort not in levels:
            raise self._settings_refused(SettingsError(
                SETTINGS_INVALID, f"effort {effort!r} is not one of {levels}"))

    async def server_info(self) -> dict | None:
        if self._client is None or self._stream_ended:
            return None
        try:
            return await self._client.get_server_info()
        except CLIConnectionError:
            # _client is assigned before connect() completes (and survives a
            # disconnect), so "not connected" is "no live info", not a failure.
            return None

    async def context_usage(self) -> dict:
        if self._client is None or self._stream_ended:
            return {}
        try:
            return await self._client.get_context_usage()
        except CLIConnectionError:
            return {}

    async def apply_flag_settings(self, patch: dict) -> dict:
        """Write *patch* into the running CLI's flag-layer settings (D-14) and return
        its reply. Refusals raise ``SettingsError`` logged at INFO.

        Sent raw on the SDK's control channel, the seam D-9's rewind uses: the SDK has
        no ``apply_flag_settings`` method. Writes are serialized and each reply awaited
        before the next goes out. A write whose reply never came (timeout, transport)
        is ``SETTINGS_FAILED``: it may or may not have landed."""
        async with self._flag_settings_lock:
            if not flag_settings_enabled():
                raise self._settings_refused(SettingsError(
                    SETTINGS_UNAVAILABLE, "flag settings are off (VIBERPIT_FLAG_SETTINGS_ENABLED)"))
            if self._client is None or self._stream_ended:
                raise self._settings_refused(SettingsError(SETTINGS_UNAVAILABLE,
                                                           "session not live"))
            send = getattr(getattr(self._client, "_query", None), "_send_control_request",
                           None)
            if send is None:
                raise self._settings_refused(SettingsError(
                    SETTINGS_UNAVAILABLE, "SDK client has no control channel"))
            try:
                resp = await send({"subtype": "apply_flag_settings", "settings": dict(patch)},
                                  timeout=SETTINGS_CONTROL_TIMEOUT_S)
            except Exception as exc:
                if _is_control_error_reply(exc):
                    raise self._settings_refused(SettingsError(SETTINGS_REFUSED,
                                                               str(exc))) from exc
                code = (SETTINGS_UNAVAILABLE if isinstance(exc, CLIConnectionError)
                        else SETTINGS_FAILED)
                raise self._settings_refused(SettingsError(
                    code, f"no reply to apply_flag_settings: {exc}")) from exc
        log.info("driver.apply_flag_settings session=%s keys=%s", self.session_id,
                 sorted(patch))
        return resp if isinstance(resp, dict) else {}

    async def set_remote_control(self, enabled: bool) -> dict:
        """Turn the CLI's Remote Control bridge on or off and return its reply: on
        answers ``{session_url, connect_url, environment_id}``, off answers ``{}``.
        Refusals raise ``RemoteControlError`` logged at INFO.

        Sent raw on the SDK's control channel (the ``apply_flag_settings`` seam): the SDK
        has no method for it, and the settings.json ``remoteControlAtStartup`` key is
        read only by the interactive REPL. Gated on ``VIBERPIT_REMOTE_CONTROL_ENABLED``
        for enabling; turning it off is always sent."""
        from server.sessions import remote_control as rc
        if enabled and not rc.remote_control_enabled():
            raise self._remote_control_refused(rc.RemoteControlError(
                rc.REMOTE_CONTROL_UNAVAILABLE,
                "remote control is off (VIBERPIT_REMOTE_CONTROL_ENABLED)"))
        if self._client is None or self._stream_ended:
            raise self._remote_control_refused(rc.RemoteControlError(
                rc.REMOTE_CONTROL_NOT_LIVE, "session not live"))
        send = getattr(getattr(self._client, "_query", None), "_send_control_request", None)
        if send is None:
            raise self._remote_control_refused(rc.RemoteControlError(
                rc.REMOTE_CONTROL_NOT_LIVE, "SDK client has no control channel"))
        try:
            resp = await send(rc.control_request(enabled),
                              timeout=rc.REMOTE_CONTROL_TIMEOUT_S)
        except Exception as exc:
            if _is_control_error_reply(exc):
                raise self._remote_control_refused(rc.RemoteControlError(
                    rc.REMOTE_CONTROL_REFUSED, str(exc))) from exc
            code = (rc.REMOTE_CONTROL_NOT_LIVE if isinstance(exc, CLIConnectionError)
                    else rc.REMOTE_CONTROL_FAILED)
            raise self._remote_control_refused(rc.RemoteControlError(
                code, f"no reply to remote_control: {exc}")) from exc
        log.info("driver.remote_control session=%s enabled=%s", self.session_id,
                 bool(enabled))
        # The CLI answered: its bridge is open (or closed). Only an open bridge can
        # carry a prompt typed in the Claude apps (translator._prompt_echo).
        self._tr.remote_bridge_open = bool(enabled)
        # A bridge opened now is a new claude.ai session with its own title.
        self._bridge_title_sent = None
        return resp if isinstance(resp, dict) else {}

    async def push_bridge_title(self, title: str) -> bool:
        """Give this CLI's open Remote Control bridge ``title`` as its name, so the Claude
        apps list the session under the name it has here. Returns True when sent.

        The CLI never relays its own ai-title to the bridge, so claude.ai titles the
        session itself. ``rename_session`` with ``source: "host"`` (a rename made in the
        hosting app) is the request the CLI turns into the bridge's title; it also
        writes the name into the transcript as the session's own title. So this is a
        no-op unless a bridge is open (a session nobody sees in the apps keeps its
        transcript untouched), and a title already given to this bridge is not resent.
        Best effort: a failure is logged at INFO, never raised, and the next call
        retries."""
        title = (title or "").strip()
        if not title or not self._tr.remote_bridge_open:
            return False
        if self._client is None or self._stream_ended or title == self._bridge_title_sent:
            return False
        send = getattr(getattr(self._client, "_query", None), "_send_control_request", None)
        if send is None:
            return False
        from server.sessions import remote_control as rc
        request: dict[str, object] = {"subtype": "rename_session", "title": title,
                                   "source": "host"}
        if self._tr.session_id:
            # The CLI refuses rather than name a session it has since moved on from.
            request["session_id"] = self._tr.session_id
        try:
            await send(request, timeout=rc.BRIDGE_TITLE_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 — best effort, retried next push
            log.info("driver.bridge_title failed session=%s error=%s: %s",
                     self.session_id, type(exc).__name__, exc)
            return False
        self._bridge_title_sent = title
        log.info("driver.bridge_title session=%s title=%r", self.session_id, title)
        return True

    async def push_oauth_token(self, token: str) -> None:
        """Hand the running CLI a fresh ``CLAUDE_CODE_OAUTH_TOKEN`` (Remote Control's live
        token rotation, plan 2026-11-24 Task B). Returns once the CLI confirmed it applied
        the key; refusals raise ``RemoteControlError`` logged at INFO. The token is never
        logged.

        Written raw to the SDK transport as a TOP-LEVEL ``update_environment_variables``
        line (spike E4; a ``control_request`` subtype of that name is rejected as
        unsupported). With a ``request_id`` the CLI answers a ``control_response`` whose
        ``response.applied`` lists the keys it took; the SDK's reader resolves that reply
        through its pending-control table like any control reply, so it is awaited there,
        bounded by ``remote_control.TOKEN_PUSH_TIMEOUT_S``. ``REMOTE_CONTROL_NOT_LIVE``: no live CLI or
        transport. ``REMOTE_CONTROL_REFUSED``: an error reply, or the key not applied.
        ``REMOTE_CONTROL_FAILED``: no reply in time (it may or may not have landed)."""
        from server.sessions import remote_control as rc
        async with self._env_push_lock:
            client = self._client
            if client is None or self._stream_ended:
                raise self._remote_control_refused(rc.RemoteControlError(
                    rc.REMOTE_CONTROL_NOT_LIVE, "session not live"))
            write = getattr(getattr(client, "_transport", None), "write", None)
            query = getattr(client, "_query", None)
            pending = getattr(query, "pending_control_responses", None)
            results = getattr(query, "pending_control_results", None)
            if write is None or not isinstance(pending, dict) or not isinstance(results, dict):
                raise self._remote_control_refused(rc.RemoteControlError(
                    rc.REMOTE_CONTROL_NOT_LIVE, "SDK client has no raw transport"))
            request_id = f"viberpit_env_{uuid.uuid4().hex[:12]}"
            replied = asyncio.Event()
            # The SDK's reader calls ``.set()`` on whatever it finds here (an anyio Event
            # in its own requests); asyncio's has the same method.
            pending[request_id] = replied
            line = json.dumps({"type": "update_environment_variables",
                               "request_id": request_id,
                               "variables": {"CLAUDE_CODE_OAUTH_TOKEN": token}})
            try:
                await write(line + "\n")
                await asyncio.wait_for(replied.wait(), timeout=rc.TOKEN_PUSH_TIMEOUT_S)
                result = results.get(request_id)
            except CLIConnectionError as exc:
                raise self._remote_control_refused(rc.RemoteControlError(
                    rc.REMOTE_CONTROL_NOT_LIVE, f"transport closed: {type(exc).__name__}")
                ) from None
            except asyncio.TimeoutError:
                raise self._remote_control_refused(rc.RemoteControlError(
                    rc.REMOTE_CONTROL_FAILED, "no reply to update_environment_variables")
                ) from None
            except Exception as exc:  # noqa: BLE001 — never echo the line (it holds the token)
                raise self._remote_control_refused(rc.RemoteControlError(
                    rc.REMOTE_CONTROL_FAILED,
                    f"update_environment_variables not sent: {type(exc).__name__}")) from None
            finally:
                pending.pop(request_id, None)
                results.pop(request_id, None)
        if isinstance(result, Exception):
            raise self._remote_control_refused(rc.RemoteControlError(
                rc.REMOTE_CONTROL_REFUSED, f"update_environment_variables refused: {result}"))
        reply = result.get("response") if isinstance(result, dict) else None
        applied = reply.get("applied") if isinstance(reply, dict) else None
        if not isinstance(applied, list) or "CLAUDE_CODE_OAUTH_TOKEN" not in applied:
            raise self._remote_control_refused(rc.RemoteControlError(
                rc.REMOTE_CONTROL_REFUSED, "the CLI did not apply the token"))
        log.info("driver.oauth_token_pushed session=%s", self.session_id)

    def _remote_control_refused(self, err: Exception) -> Exception:
        """Log an expected Remote Control refusal (INFO: a WARNING would auto-file an
        issue)."""
        log.info("driver.remote_control refused session=%s error_data=%s message=%s",
                 self.session_id, getattr(err, "error_data", None), err)
        return err

    async def reload_plugins(self, *, hold_on_cache_impact: bool = True) -> dict:
        """Ask the running CLI to reload its plugins (D-16c) and return the reduced
        ``plugin_reload.outcome`` dict. Refusals raise ``ReloadError`` logged at INFO.

        Sent raw on the SDK's control channel (the ``apply_flag_settings`` seam): the SDK
        has no method for it. Refused while a turn is live, since a reload can change the
        tool list under it — and the send runs inside ``rewind_hold``, the driver's one
        idle claim, so a prompt arriving during the (up to ``RELOAD_CONTROL_TIMEOUT_S``)
        control request is queued and started after the reload, never under it. A held
        driver (a rewind or another reload) or a live turn is ``RELOAD_BUSY``."""
        if self._client is None or self._stream_ended:
            raise self._reload_refused(ReloadError(RELOAD_UNAVAILABLE, "session not live"))
        send = getattr(getattr(self._client, "_query", None), "_send_control_request", None)
        if send is None:
            raise self._reload_refused(ReloadError(
                RELOAD_UNAVAILABLE, "SDK client has no control channel"))
        try:
            async with self.rewind_hold():
                try:
                    resp = await send(reload_request(hold_on_cache_impact),
                                      timeout=RELOAD_CONTROL_TIMEOUT_S)
                except Exception as exc:
                    if _is_control_error_reply(exc):
                        raise self._reload_refused(
                            ReloadError(RELOAD_REFUSED, str(exc))) from exc
                    code = (RELOAD_UNAVAILABLE if isinstance(exc, CLIConnectionError)
                            else RELOAD_FAILED)
                    raise self._reload_refused(ReloadError(
                        code, f"no reply to reload_plugins: {exc}")) from exc
        except RewindError as err:  # the hold refused: mid-turn, held, or not live
            if err.code == REWIND_BUSY:
                raise self._reload_refused(ReloadError(
                    RELOAD_BUSY, "session is mid-turn or held by another operation")) from err
            raise self._reload_refused(ReloadError(RELOAD_UNAVAILABLE, str(err))) from err
        result = reload_outcome(resp)
        log.info("driver.reload_plugins session=%s outcome=%s plugins=%d", self.session_id,
                 result["outcome"], len(result["plugins"]))
        return result

    def _reload_refused(self, err: ReloadError) -> ReloadError:
        """Log an expected reload refusal (INFO: a WARNING would auto-file an issue)."""
        log.info("driver.reload_plugins refused session=%s code=%s message=%s",
                 self.session_id, err.code, err.message)
        return err

    def _settings_refused(self, err: SettingsError) -> SettingsError:
        """Log an expected settings refusal (INFO: a WARNING would auto-file an issue)."""
        log.info("driver.apply_flag_settings refused session=%s error_data=%s message=%s",
                 self.session_id, err.error_data, err)
        return err

    async def _report_fast_mode_state(self, source) -> None:
        """Hand the CLI's live fast-mode state in *source* (an ``initialize`` reply or a
        ``system/init`` payload) to the callback. Best-effort, DEBUG on failure."""
        if self._on_fast_mode_state is None:
            return
        state, reason = live_fast_mode(source)
        if state is None:
            return
        try:
            await self._on_fast_mode_state(self.session_id, state, reason)
        except Exception:
            log.debug("on_fast_mode_state failed session=%s", self.session_id, exc_info=True)

    async def _report_model_options(self) -> None:
        """Report the CLI's model list (D-14) once per CLI start, from the ``initialize``
        reply the SDK already holds. When the callback says the stored fast mode was
        dropped, send ``{"fastMode": false}`` — best-effort: this CLI was spawned with
        it on. Best-effort throughout, DEBUG on failure (a refusal is INFO already).

        The same read reports the CLI's output styles (D-16a, ``on_output_styles``)."""
        if (self._on_model_options is None and self._on_fast_mode_state is None
                and self._on_output_styles is None):
            return
        try:
            info = await self.server_info()
            if info is None:
                return
            await self._report_fast_mode_state(info)
            styles = output_styles(info)
            if self._on_output_styles is not None and styles is not None:
                fix = await self._on_output_styles(self.session_id, styles,
                                                   live_output_style(info))
                if isinstance(fix, str) and fix:
                    # The CLI started on a style it does not list: apply the fallback.
                    with contextlib.suppress(SettingsError):
                        await self.apply_flag_settings({OUTPUT_STYLE_KEY: fix})
            if self._on_model_options is None:
                return
            dropped = await self._on_model_options(self.session_id, model_options(info))
            if dropped:
                with contextlib.suppress(SettingsError):
                    await self.apply_flag_settings({FAST_MODE_KEY: False})
        except Exception:
            log.debug("on_model_options failed session=%s", self.session_id, exc_info=True)

    @contextlib.asynccontextmanager
    async def rewind_hold(self) -> AsyncIterator[None]:
        """Claim the idle driver for a whole rewind sequence (D-9).

        The orchestrator runs dry run → undo backup → ``rewind_files`` →
        ``rewind_conversation`` inside ONE hold, so no prompt can start a turn between
        those steps (a turn there would race the file restore and the cut). Entry runs
        the busy check once and sets the claim with no await in between, so
        check-and-claim cannot interleave with another coroutine. While held,
        ``_start_turn`` QUEUES a prompt on the path a concurrent start already takes;
        on exit — normal, error or cancellation — the claim is released and the queue
        head is started as ``_end_turn`` dequeues. A second hold refuses ``REWIND_BUSY``.

        The rewind methods re-run the same busy check inside the hold (the hold itself
        is not "busy"), which also catches a CLI-initiated turn opened meanwhile."""
        if self._rewind_held:
            raise self._rewind_refused(RewindError(REWIND_BUSY, "another rewind is in progress"))
        self._rewind_check_idle()
        self._rewind_held = True
        log.info("driver.rewind_hold claimed session=%s", self.session_id)
        try:
            yield
        except BaseException:
            # Unwinding from the body's error: the drain's own failure must not mask
            # it. CancelledError is not caught here, so a cancel still propagates.
            try:
                await self._release_rewind_hold()
            except Exception:
                log.info("driver.rewind_hold: dequeue after a failed rewind failed "
                         "session=%s", self.session_id, exc_info=True)
            raise
        else:
            await self._release_rewind_hold()

    async def _release_rewind_hold(self) -> None:
        self._rewind_held = False
        log.info("driver.rewind_hold released session=%s queue_depth=%d",
                 self.session_id, len(self._queue))
        # Finishes even when the holder was cancelled, so a queued prompt is never
        # stranded; the caller's cancellation is re-raised afterwards (#1164).
        await run_to_completion(self._drain_after_rewind(),
                                name=f"driver-rewind-drain:{self.session_id}")

    async def _drain_after_rewind(self) -> None:
        """Start the queue head a rewind hold deferred (``_end_turn``'s dequeue). The
        idle checks and the pop run with no await between them."""
        if (not self._queue or self._stream_ended or self._closing or self._rewind_held
                or self._starting_turn or self._turn_live()):
            return
        text, images, context, origin = self._queue.pop(0)
        log.info("driver.rewind_hold: dequeuing prompt session=%s remaining=%d",
                 self.session_id, len(self._queue))
        self._emit(ev.QueueUpdate(self.queue_wire()))
        await self._start_turn(text, images, context=context, origin=origin)

    async def rewind_files(self, user_message_id: str, *, dry_run: bool) -> dict:
        """Restore (or, with ``dry_run``, preview) the files Claude edited since prompt
        ``user_message_id``. Returns the CLI reply; a refusal raises ``RewindError``.

        Sent raw on the SDK's control channel: the SDK's own ``rewind_files()`` has no
        ``dry_run`` and drops the reply. The CLI's handler has no turn guard of its own,
        so the driver refuses while a turn runs or a card is pending. Run a multi-step
        sequence inside :meth:`rewind_hold`."""
        resp = await self._rewind_control(files_request(user_message_id, dry_run=dry_run))
        if resp.get("canRewind") is not True:
            raise self._rewind_refused(map_cli_error(resp))
        log.info("driver.rewind_files session=%s dry_run=%s files=%s", self.session_id,
                 dry_run, len(resp.get("filesChanged") or ()))
        return resp

    async def rewind_conversation(self, target_uuid: str, *, last_seen: str | None) -> dict:
        """Cut the conversation before prompt ``target_uuid`` (exclusive: the target is
        dropped and returned as ``prefillText``). ``last_seen`` is the newest prompt
        uuid the caller knows of. Returns the CLI reply; a refusal raises ``RewindError``."""
        resp = await self._rewind_control(conversation_request(target_uuid, last_seen=last_seen))
        if resp.get("rewound") is not True:
            raise self._rewind_refused(map_cli_error(resp))
        log.info("driver.rewind_conversation session=%s target=%s", self.session_id,
                 target_uuid)
        return resp

    def rewind_busy(self) -> bool:
        """Is a turn starting, running, or waiting on a permission card or question? The
        one busy test behind every rewind refusal, and the orchestrator's undo gate."""
        return bool(self._starting_turn or self._turn_live() or self._reg.pending(self.session_id)
                    or self._qreg.pending(self.session_id))

    def _rewind_check_idle(self) -> None:
        """Refuse unless the client is live and idle. Synchronous: no await between this
        check and whatever the caller does next."""
        if self._client is None or self._stream_ended:
            raise self._rewind_refused(RewindError(REWIND_UNAVAILABLE, "session not live"))
        if self.rewind_busy():
            raise self._rewind_refused(RewindError(REWIND_BUSY,
                                                   "a turn is running or awaiting input"))

    async def _rewind_control(self, request: dict) -> dict:
        """One rewind control request on the idle live client. Every refusal is a
        ``RewindError`` logged at INFO; nothing here logs at WARNING.

        A request that changes state (anything but a dry run) whose reply never came —
        a timeout or a transport failure — may or may not have been applied. That raises
        ``REWIND_FAILED`` with ``reason=outcome_unknown``, so the caller restores from
        its own backup rather than assume nothing happened."""
        self._rewind_check_idle()
        # The internal method the SDK's own ``rewind_files()`` calls. Pinned by
        # ``test_rewind_driver`` (the SDK seam) and ``test_rewind_cli_contract`` (the
        # reply shapes from the installed binary).
        send = getattr(getattr(self._client, "_query", None), "_send_control_request", None)
        if send is None:
            raise self._rewind_refused(RewindError(REWIND_UNAVAILABLE,
                                                   "SDK client has no control channel"))
        mutating = request.get("dry_run") is not True
        try:
            resp = await send(request, timeout=REWIND_CONTROL_TIMEOUT_S)
        except Exception as exc:
            if _is_control_error_reply(exc):
                # The CLI answered with a control ``error``: a definite refusal.
                raise self._rewind_refused(map_cli_error({"error": str(exc)})) from exc
            if mutating:
                raise self._rewind_refused(RewindError(
                    REWIND_FAILED, f"no reply to {request.get('subtype')}: {exc}",
                    reason=REWIND_OUTCOME_UNKNOWN)) from exc
            code = REWIND_UNAVAILABLE if isinstance(exc, CLIConnectionError) else REWIND_FAILED
            raise self._rewind_refused(RewindError(code, str(exc))) from exc
        return resp if isinstance(resp, dict) else {}

    def _rewind_refused(self, err: RewindError) -> RewindError:
        """Log an expected refusal (INFO: a WARNING would auto-file an issue)."""
        log.info("driver.rewind refused session=%s error_data=%s message=%s",
                 self.session_id, err.error_data, err)
        return err

    @property
    def last_mcp_status(self) -> list:
        """The last sanitized snapshot, without a round-trip (never raises)."""
        return list(self._mcp_last)

    async def mcp_status(self) -> list:
        """Fresh sanitized status when live; the last snapshot otherwise."""
        if self._client is None or self._stream_ended or self._mcp_unsupported:
            return list(self._mcp_last)
        await self._poll_mcp_status()
        return list(self._mcp_last)

    async def reconnect_mcp_server(self, name: str) -> None:
        if self._client is None or self._stream_ended:
            raise RuntimeError("session not live")
        await self._client.reconnect_mcp_server(name)
        self._mcp_auth_latch.pop(name, None)
        await self._poll_mcp_status()

    async def toggle_mcp_server(self, name: str, enabled: bool) -> None:
        """User-initiated live toggle (the CLI mirrors it into its own project state)."""
        if self._client is None or self._stream_ended:
            raise RuntimeError("session not live")
        await self._client.toggle_mcp_server(name, enabled)
        # Keep the enforcement set consistent with the user's choice, or a later CLI restart
        # (/clear reconnect) would re-apply the stale repo rule over it.
        desired = [n for n in (self._desired_disabled_mcp or []) if n != name]
        if not enabled:
            desired.append(name)
        self._desired_disabled_mcp = desired
        # Per-tool denies stay composed while a server is off (a deny for an absent
        # server is a no-op), so they are already in force when it reconnects: no resend.
        await self._poll_mcp_status()

    @property
    def mcp_tool_rules(self):
        """The per-tool rules the CLI has ACCEPTED (``McpToolRules``) — what this session
        really runs under — or None when there are none (kill switch off, no loader). An
        unreadable read is the empty ``McpToolRules()`` (every tool on, not enforced).
        Never a desired state the CLI refused."""
        return self._mcp_tool_rules

    @property
    def mcp_tools_enforced(self) -> bool:
        """False when the per-tool rules could not be read or applied at CLI start (after
        one retry each): the CLI runs with every tool on until a live toggle (which
        re-reads unreadable rules) or a restart lands."""
        return self._mcp_tools_enforced

    async def _send_permissions(self, permissions: dict) -> None:
        """THE one sender of the flag-layer ``permissions`` key (D-16b): *permissions* is
        always a whole ``flag_settings.compose_permissions`` object. Refusals raise
        ``SettingsError`` (INFO). Callers hold ``_mcp_tool_lock``."""
        await self.apply_flag_settings({PERMISSIONS_KEY: permissions})

    async def _apply_tool_rules_locked(self, rules) -> None:
        """Compose *rules*, send the whole object and — only once the CLI accepted it —
        record them as applied and desired. THE compose-send-assign step; the caller
        holds ``_mcp_tool_lock``, so no two composes interleave. Raises ``SettingsError``
        and leaves the applied state untouched on a refusal. Enforced again only when
        *rules* came from a successful read (not the unreadable stand-in)."""
        await self._send_permissions(compose_permissions(rules))
        self._mcp_tool_rules = self._mcp_tool_desired = rules
        self._mcp_tools_enforced = not self._mcp_tool_rules_unread

    async def _read_mcp_tool_rules(self):
        """``(ok, rules)`` from the loader, retried once. ``rules`` None = the feature does
        not apply (kill switch). ``ok`` False = unreadable twice. Never swallows the
        caller's cancellation (``except Exception``)."""
        for attempt in range(2):
            try:
                return True, await self._load_mcp_tool_rules(self.session_id)
            except Exception:
                log.debug("mcp tool rules read failed session=%s attempt=%d",
                          self.session_id, attempt + 1, exc_info=True)
        return False, None

    def _report_mcp_tools_not_applied(self, reason: str) -> None:
        log.warning("mcp tool denies not applied session=%s error=%s", self.session_id, reason)
        self._emit(ev.ErrorEvent(
            MCP_TOOLS_NOT_APPLIED,
            "Tool settings not applied — every MCP tool is on. Restart the session."))

    async def _apply_mcp_tool_denies(self) -> None:
        """Once per CLI start, right after ``initialize`` and before the first prompt: load
        the persisted per-tool rules and send the composed denies (an empty deny set sends
        nothing: a fresh CLI has none). A failed read or send is retried once; a second
        failure leaves the session ``mcp_tools_enforced=False`` with every tool on, logs a
        WARNING and posts an error notice. An unreadable read keeps an EMPTY (non-None)
        desired state so a later live toggle re-reads and re-establishes the rules. A
        start never fails on it."""
        if self._load_mcp_tool_rules is None:
            return
        async with self._mcp_tool_lock:
            self._mcp_tools_enforced = True
            self._mcp_tool_rules_unread = False
            ok, rules = await self._read_mcp_tool_rules()
            if not ok:
                self._mcp_tool_rules_unread = True
                self._mcp_tool_rules = self._mcp_tool_desired = McpToolRules()
                self._mcp_tools_enforced = False
                reason = "rules unreadable"
            else:
                self._mcp_tool_rules = self._mcp_tool_desired = rules
                if rules is None or not compose_permissions(rules)["deny"]:
                    return
                self._mcp_tool_rules = McpToolRules()       # applied so far: nothing
                failure: Exception | None = None
                for _attempt in range(2):
                    try:
                        await self._apply_tool_rules_locked(rules)
                        return
                    except Exception as exc:
                        failure = exc
                self._mcp_tools_enforced = False
                reason = str(getattr(failure, "error_data", None) or type(failure).__name__)
        self._report_mcp_tools_not_applied(reason)

    async def set_mcp_tool_override(self, server: str, tool: str, enabled: bool, *,
                                    persist: Callable[[bool | None], Awaitable[bool | None]]
                                    | None = None) -> None:
        """A live per-tool toggle (D-16b), as ONE critical section under
        ``_mcp_tool_lock``: write the override (``persist(enabled)``, which returns the
        value it replaced), add it to the desired rules, compose and send the WHOLE
        ``permissions`` object (``deny: []`` restores every tool), and record it as
        applied once the CLI accepts. Concurrent toggles serialize, so the DB and the CLI
        end in the same order and none is lost.

        Any failure compensates before the lock is released (``_undo_tool_override``):
        a refusal raises ``SettingsError`` with the applied state unchanged; a timeout or
        a cancellation leaves the CLI unknown and is handled there. The caller's
        cancellation is always re-raised."""
        async with self._mcp_tool_lock:
            if self._mcp_tool_rules_unread:
                # The start-time read failed: re-read so this compose carries the real
                # defaults and overrides; still unreadable -> compose from the empty
                # stand-in and stay not enforced.
                ok, rules = await self._read_mcp_tool_rules()
                if ok and rules is not None:
                    self._mcp_tool_rules_unread = False
                    self._mcp_tool_desired = rules
            desired = self._mcp_tool_desired
            if desired is None:
                raise self._settings_refused(SettingsError(
                    MCP_TOOLS_UNAVAILABLE, "no per-tool rules on this session"))
            previous = await self._persist_tool_override(persist, enabled, desired)
            try:
                await self._apply_tool_rules_locked(desired.with_override(server, tool, enabled))
            except BaseException as exc:
                await run_to_completion(
                    self._undo_tool_override(exc, desired, persist, previous),
                    name=f"mcp-tool-undo:{self.session_id}")
                raise

    async def _persist_tool_override(self, persist, enabled: bool, desired) -> bool | None:
        """The forward write of a live toggle, run to completion (``run_to_completion``)
        so a cancel never abandons a statement mid-flight (#2726) and the value it
        replaced is always known. A cancel that landed during it runs the same undo as a
        cancelled apply — restore that value, resend the pre-toggle rules — and is then
        re-raised. A write that failed on its own raises with nothing written."""
        if persist is None:
            return None
        replaced: list[bool | None] = []

        async def write() -> None:
            replaced.append(await persist(enabled))
        try:
            await run_to_completion(write(), name=f"mcp-tool-write:{self.session_id}")
        except asyncio.CancelledError as exc:
            if replaced:
                await run_to_completion(
                    self._undo_tool_override(exc, desired, persist, replaced[0]),
                    name=f"mcp-tool-undo:{self.session_id}")
            raise
        return replaced[0]

    async def _undo_tool_override(self, exc: BaseException, desired, persist,
                                  previous: bool | None) -> None:
        """Compensate a failed live toggle, still under ``_mcp_tool_lock`` (and run to
        completion even if the caller is cancelled): restore only the override this call
        wrote over, then make the CLI match.

        - A refusal (the CLI answered ``error``): nothing landed; the applied state stands.
        - A timeout (``SETTINGS_FAILED``) or a cancellation: the write may have landed. The
          pre-toggle rules are resent once so the CLI matches the restored DB; if that
          resend fails too, the applied state is unknown and the session reads
          ``mcp_tools_enforced=False`` (INFO) until the next successful compose.

        Never raises: the caller re-raises the original failure."""
        try:
            if persist is not None:
                await persist(previous)
            if (isinstance(exc, asyncio.CancelledError)
                    or getattr(exc, "code", None) == SETTINGS_FAILED):
                try:
                    await self._apply_tool_rules_locked(desired)
                except Exception:
                    self._mcp_tools_enforced = False
                    log.info("mcp tool state unknown after an interrupted toggle session=%s",
                             self.session_id)
        except Exception:
            self._mcp_tools_enforced = False
            log.warning("mcp tool override not restored session=%s", self.session_id,
                        exc_info=True)

    async def _poll_mcp_status(self) -> list | None:
        """One get_mcp_status round-trip -> emit + persist. Best-effort, DEBUG on failure.

        A failure latches ``_mcp_unsupported`` (old CLI / transient): one DEBUG line and
        no retry storm; a session restart clears it."""
        if (self._mcp_unsupported or self._closing or self._client is None or self._stream_ended
                or not get_settings().mcp_status_enabled):
            return None
        try:
            raw = await self._client.get_mcp_status()
        except Exception:
            self._mcp_unsupported = True
            log.debug("mcp_status pull failed session=%s", self.session_id, exc_info=True)
            return None
        creds = await asyncio.to_thread(read_mcp_oauth, self.config_dir)
        self._mcp_base = sanitize_statuses(raw, credentials=creds)
        for name, (_err, fp) in list(self._mcp_auth_latch.items()):
            if token_fingerprint(creds, name) != fp:      # a re-auth landed
                del self._mcp_auth_latch[name]
        return await self._publish_mcp_status()

    async def _publish_mcp_status(self) -> list:
        """Apply the auth latch to the last sanitized snapshot, then emit + persist it."""
        states = apply_auth_latch(self._mcp_base,
                                  {n: err for n, (err, _fp) in self._mcp_auth_latch.items()})
        self._mcp_last = states
        self._emit(ev.McpStatus(servers=states))
        if self._on_mcp_status is not None:
            try:
                await self._on_mcp_status(self.session_id, states)
            except Exception:
                log.debug("on_mcp_status persist failed session=%s", self.session_id, exc_info=True)
        return states

    _MCP_TOOL_CALLS_MAX = 256

    def _note_mcp_tool_call(self, e: ev.ToolCall) -> None:
        """Remember an in-flight third-party MCP call (sub-agents' included) so its result
        can be attributed to a server. Bounded: a call whose result never lands ages out."""
        self._mcp_tool_calls[e.tool_id] = e.name
        while len(self._mcp_tool_calls) > self._MCP_TOOL_CALLS_MAX:
            del self._mcp_tool_calls[next(iter(self._mcp_tool_calls))]

    async def _observe_mcp_result(self, e: ev.ToolResult) -> None:
        """Latch (or clear) an observed auth failure and re-emit the cached snapshot.

        Never a control round-trip here: this runs inside the event pump."""
        server = server_for_tool(self._mcp_tool_calls.pop(e.tool_id, None),
                                 [s.name for s in self._mcp_base])
        if server is None or self._closing:
            return
        marker = observed_auth_failure(e.ok, e.payload)
        if marker is not None:
            creds = await asyncio.to_thread(read_mcp_oauth, self.config_dir)
            entry = (rejected_error(marker), token_fingerprint(creds, server))
            if self._mcp_auth_latch.get(server) == entry:
                return
            self._mcp_auth_latch[server] = entry
            log.info("mcp auth rejected session=%s server=%s", self.session_id, server)
        elif e.ok and server in self._mcp_auth_latch:
            del self._mcp_auth_latch[server]
        else:
            return
        await self._publish_mcp_status()

    def _start_mcp_settle(self) -> None:
        if self._mcp_poll_task is None or self._mcp_poll_task.done():
            if get_settings().mcp_status_enabled:
                self._mcp_poll_task = asyncio.create_task(self._mcp_settle())

    async def _mcp_settle(self) -> None:
        """Poll once at start, then while anything is pending, capped at MCP_SETTLE_MAX_S."""
        deadline = asyncio.get_running_loop().time() + MCP_SETTLE_MAX_S
        states = await self._poll_mcp_status()
        states = await self._enforce_disabled_mcp(states) or states
        while (states and any(s.status == "pending" for s in states)
               and asyncio.get_running_loop().time() < deadline and not self._closing):
            await asyncio.sleep(MCP_SETTLE_INTERVAL_S)
            states = await self._poll_mcp_status()

    async def _enforce_disabled_mcp(self, states: list | None) -> list | None:
        """Re-apply ``desired_disabled_mcp`` through the control channel, once per CLI start.

        Runs on the first successful status poll. Returns the re-polled snapshot when it
        toggled anything, else None. Best-effort: failures are DEBUG and never raise."""
        if (not states or self._mcp_enforced or not self._desired_disabled_mcp or self._closing
                or self._client is None or self._stream_ended
                or not get_settings().mcp_scope_enabled):
            return None
        self._mcp_enforced = True
        reported = {s.name: s.status for s in states}
        toggled = False
        for name in self._desired_disabled_mcp:
            if reported.get(name) in (None, "disabled"):
                continue
            if name not in (self._desired_disabled_mcp or []):
                continue  # the user enabled it mid-pass
            try:
                await self._client.toggle_mcp_server(name, False)
                toggled = True
            except Exception:
                log.debug("mcp enforce toggle failed session=%s server=%s",
                          self.session_id, name, exc_info=True)
        return await self._poll_mcp_status() if toggled else None

    async def _emit_context_usage(self) -> None:
        """Forward exact context-window occupancy (same source as `/context`) so the
        persistent ctx% readout reflects REAL remaining context — not the per-turn
        ``turnEnd.usage`` aggregate, which sums cache reads across a turn's API calls
        and pins the readout at 0%. Best-effort: a dead client or missing data emits
        nothing (the frontend keeps its per-call approximation as a fallback)."""
        try:
            cu = await self.context_usage()
        except Exception:
            log.debug("context_usage pull failed session=%s", self.session_id, exc_info=True)
            return
        if not isinstance(cu, dict):
            return
        used, mx = cu.get("totalTokens"), cu.get("maxTokens")
        if not isinstance(used, int) or not isinstance(mx, int) or mx <= 0:
            return
        pct, model = cu.get("percentage"), cu.get("model")
        files = normalize_memory_files(cu.get("memoryFiles"))
        self._emit(ev.ContextUsage(
            used_tokens=used, max_tokens=mx,
            percentage=float(pct) if isinstance(pct, (int, float)) else round(used / mx * 100, 1),
            model=model if isinstance(model, str) else None, memory_files=files))
        # Persist the exact reading so a fresh attach can replay it (live-only otherwise).
        if self._on_context_usage is not None:
            try:
                await self._on_context_usage(self.session_id, used, mx)
            except Exception:
                log.debug("on_context_usage persist failed session=%s", self.session_id, exc_info=True)
        if files is not None and self._on_memory_files is not None:
            try:
                await self._on_memory_files(self.session_id, files)
            except Exception:
                log.debug("on_memory_files persist failed session=%s", self.session_id, exc_info=True)

    async def reconnect(self) -> None:
        """Tear down the SDK client and start a FRESH session (resume=None).

        Implements /clear: a conversation's history IS the resumed session, so
        clearing == dropping the resume handle and reconnecting. Resets per-turn
        and titling state so the new session behaves like a brand-new one.
        """
        await self._automation_fence.enter()
        predecessor_unknown = self._automation_predecessor_unknown
        # A cancelled/failed replacement must never erase the old native lifetime.
        self._automation_predecessor_unknown = True
        grace = getattr(self, "_close_grace", _CLOSE_GRACE_SEC)
        self._closing = True
        await self._stop_listener()
        if self._pump is not None and not self._pump.done():
            self._pump.cancel()
            # Same bounded reap as aclose(): a cancel-immune pump must wedge only
            # this /clear, not the driver forever (#846).
            await bounded_wait(self._pump, timeout=grace,
                               phase=f"driver.reconnect-pump:{self.session_id}",
                               cancel_grace=grace)
        self._pump = None
        if self._mcp_poll_task is not None:
            await cancel_and_reap(self._mcp_poll_task,
                                  phase=f"driver.reconnect-mcp-poll:{self.session_id}")
        if self._source is not None:
            await self._source.aclose(grace, phase=f"driver.reconnect-source:{self.session_id}")
            self._source = None
        if self._client is not None:
            closing = asyncio.ensure_future(self._client.__aexit__(None, None, None))
            completed = await bounded_wait(closing, timeout=_CLOSE_AEXIT_TIMEOUT_S,
                                           phase=f"driver.reconnect-aexit:{self.session_id}")
            if (completed and closing.done() and not closing.cancelled()
                    and closing.exception() is None):
                self._automation_predecessor_unknown = predecessor_unknown
            await self._call_sync_back()
        self.resume = None
        self._engine_session_id = None
        self._titled = False
        self._queue.clear()
        self._turn_active = False
        self._turn_started_at = None
        # A fresh client is a fresh stream: a death on the old one must not brand the
        # new one dead (or spend its one crash signal) before it says a word.
        self._stream_ended = False
        self._crash_signalled = False
        self._tr = Translator()
        self._bridge_title_sent = None
        # A fresh CLI session has no history: a header deduped against the OLD
        # session's last-sent value would leave the new one never told where the
        # user is.
        self._last_context_header = None
        client = self._factory(self.cwd, self.config_dir, self._can_use_tool, self.mode, None,
                               on_pre_compact=self._on_pre_compact)
        if inspect.isawaitable(client):
            client = await client
        self._client = client
        await client.__aenter__()
        self._source = _MessageSource(client)
        self._closing = False
        self._start_listener()
        await self._report_model_options()
        await self._apply_mcp_tool_denies()
        # Fresh CLI process: forget the old latch/snapshot and settle again.
        self._mcp_unsupported = False
        self._mcp_enforced = False
        self._mcp_last = []
        self._mcp_base = []
        self._mcp_tool_calls = {}
        self._start_mcp_settle()

    def resolve_permission(self, perm_id, decision, identity,
                           message: str | None = None) -> bool:
        # A deny ``message`` becomes this card's deny reason, which ``_can_use_tool``
        # returns to the model as ``PermissionResultDeny(message=...)``.
        return self._reg.resolve(perm_id, decision, identity, message=message)

    async def automation_work_stopped(self) -> bool:
        """Close an observed terminal execution, never infer stop from UI status.

        Resumed transcripts lack a complete live task history, so remain unknown.
        Public SDK task lifecycle messages include Bash/Monitor as well as agents.
        """
        if (self._automation_predecessor_unknown
                or not self._automation_observation_complete or not self._automation_terminal_observed
                or self._turn_live() or self._queue or self._automation_tasks
                or self._automation_background_tools):
            return False
        self._automation_fence.frozen = True
        if not self._closing:
            await self.aclose()
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise asyncio.CancelledError
        return (self._automation_close_ok and not self._automation_tasks
                and not self._automation_background_tools)

    async def _await_transcript_flush(self) -> None:
        """Wait (bounded) for the CLI to persist the turn's last assistant message.

        ``__aexit__`` terminates the subprocess and then kills it, and the completion
        teardown schedules that in the SAME tick as the turn's ResultMessage — while
        the CLI is typically still writing the reply it just streamed us. The SDK's
        own ``subprocess_cli`` warns about closing mid-flush for exactly this reason,
        and ``ensure_driver`` already waits on ``_releasing`` for it on the REBUILD
        side; this is the missing half on the teardown side (#1012, #1009).

        The condition is observable, so this waits on the fact rather than sleeping a
        guessed interval: the CLI names each assistant message with a uuid and writes
        the transcript entry under that same uuid. Bounded like every other teardown
        wait (#846) — an overrun logs the uuid it gave up on and tears down anyway.
        """
        want = self._last_assistant_uuid
        session = self._engine_session_id
        # Nothing streamed, no CLI session to look up, or the stream already ended
        # (the subprocess is gone — there is nobody left to flush anything).
        if not want or not session or not self.config_dir or self._stream_ended:
            return
        grace = getattr(self, "_flush_grace", _TRANSCRIPT_FLUSH_GRACE_S)
        if grace <= 0:
            return
        path = await self._locate_transcript(session, phase="driver.flush_wait")
        if not path:
            # Unobservable (no transcript for this engine session): never block a
            # teardown on a question that cannot be answered.
            log.debug("flush wait skipped session=%s: no transcript for %s",
                      self.session_id, session)
            return
        if await wait_for_transcript_entry(path, want, grace=grace):
            self._last_assistant_uuid = None
            return
        log.warning(
            "flush wait: CLI did not persist assistant message %s for "
            "session=%s within %.1fs — terminating anyway; that reply may be "
            "missing from the transcript (#1012)", want, self.session_id, grace)

    async def aclose(self, *, reason: str | None = None):
        """Tear the driver down. ``reason=CLOSE_REASON_RESTART`` (the orchestrator's
        daemon-shutdown ``stop()``) settles pending asks with the restart message
        rather than as a user dismissal/denial (#2922); every other close keeps the
        user-facing wording."""
        restart = reason == CLOSE_REASON_RESTART
        try:
            # No more listening: an idle driver's listener is parked on the cursor and
            # must not be counted as a live turn to flush (the grace below is for those).
            self._closing = True
            await self._stop_listener()
            self._cancel_suggest()
            if self._mcp_poll_task is not None:
                await cancel_and_reap(self._mcp_poll_task, phase=f"driver.mcp-poll:{self.session_id}")
            self._reg.deny_all(self.session_id,
                               reason=RESTART_ASK_MESSAGE if restart else None)
            self._qreg.deny_all(self.session_id,
                                mode=QUESTION_MODE_INTERRUPTED if restart else None)
            grace = getattr(self, "_close_grace", _CLOSE_GRACE_SEC)
            if self._pump is not None and not self._pump.done():
                # A turn wedged mid-tool-call must not be abandoned: hard-cancelling the
                # drain kills the subprocess before the CLI writes its synthetic
                # "[Request interrupted by user for tool use]" result, orphaning the
                # tool_use and dead-ending the next resume (see transcript_repair).
                # Interrupt and give the CLI a bounded chance to flush; only cancel if it
                # doesn't finish in time. Drop queued prompts first so the drain's finally
                # can't launch a fresh turn while we're closing.
                self._queue.clear()
                if self._turn_active and self._client is not None:
                    # interrupt() awaits a control-channel reply from the CLI — a wedged
                    # subprocess left it blocked forever, hanging every close (#846).
                    await bounded_wait(self._client.interrupt(), timeout=grace,
                                       phase=f"driver.interrupt:{self.session_id}",
                                       cancel_grace=grace)
                # asyncio.wait, not wait_for(shield(...)): both leave the pump running on
                # overrun, but wait_for's CancelledError is indistinguishable from OUR own
                # (this close runs inside the drain), and swallowing that stalls the stop
                # budget (#1164).
                await asyncio.wait({self._pump}, timeout=grace)
                if not self._pump.done():
                    self._pump.cancel()
                    # The reap must be bounded too: a pump wedged in an uncancellable
                    # region (mid-to_thread, or a stream that swallows the cancel)
                    # otherwise blocks close forever (#846).
                    await bounded_wait(self._pump, timeout=grace,
                                       phase=f"driver.pump:{self.session_id}",
                                       cancel_grace=grace)
            if self._source is not None:
                await self._source.aclose(grace, phase=f"driver.source:{self.session_id}")
            # LAST thing before terminate: the CLI is still running here, so it still has
            # a chance to finish writing the reply it just streamed (#1012).
            await self._await_transcript_flush()
            if self._client:
                closing = asyncio.ensure_future(self._client.__aexit__(None, None, None))
                completed = await bounded_wait(closing, timeout=_CLOSE_AEXIT_TIMEOUT_S,
                                               phase=f"driver.aexit:{self.session_id}")
                self._automation_close_ok = (completed and closing.done()
                                             and not closing.cancelled()
                                             and closing.exception() is None)
            await self._remove_sandbox_tmp()
            # Final sync_back: capture any token rotation that occurred during the
            # session (e.g. a long-running session where the SDK refreshed but the
            # drain's finally sync_back already ran before the close was requested).
            await self._call_sync_back()
            if self._assistant_api is not None:
                try:
                    await self._assistant_api.aclose()
                finally:
                    assistant_sessions_live.dec()
        finally:
            # End every subscriber's stream even when a close step raised: a pump
            # parked on a queue nobody will ever feed again otherwise lives forever
            # (supervise() keeps it alive — #1690).
            for q in self._subscribers:
                q.put_nowait(_STREAM_DONE)
        await self._automation_fence.closed(self)


class ClaudeAgentDriverFactory(AgentDriverFactory):
    """Construct Claude drivers while keeping the SDK factory below the engine seam."""

    #: Republished from the driver class (never restated) so orchestration can ask
    #: what this engine supports before a driver exists — see
    #: ``AgentDriverRegistry.capabilities_for``.
    capabilities = ClaudeAgentDriver.capabilities

    def __init__(self, sdk_factory_for_session: Callable[[str], object],
                 permission_registry: PermissionRegistry) -> None:
        self._sdk_factory_for_session = sdk_factory_for_session
        self._permission_registry = permission_registry

    def create(self, config: AgentDriverConfig) -> ClaudeAgentDriver:
        return ClaudeAgentDriver(
            config.session_id,
            config.account,
            config.cwd,
            config.config_dir,
            mode=config.mode,
            sdk_factory=self._sdk_factory_for_session(config.session_id),
            registry=self._permission_registry,
            identity=config.identity,
            resume=config.resume,
            on_session_id=config.on_engine_session_id,
            on_sync_back=config.on_sync_back,
            on_status=config.on_status,
            on_context_usage=config.on_context_usage,
            on_memory_files=config.on_memory_files,
            on_model_options=config.on_model_options,
            on_fast_mode_state=config.on_fast_mode_state,
            on_output_styles=config.on_output_styles,
            on_mcp_status=config.on_mcp_status,
            on_sub_agents_changed=config.on_sub_agents_changed,
            on_background_work_changed=config.on_background_work_changed,
            on_turn_anchor=config.on_turn_anchor,
            on_prompt_uuid=config.on_prompt_uuid,
            on_record_condense_ms=config.on_record_condense_ms,
            get_condense_estimate=config.get_condense_estimate,
            on_recoverable_failure=config.on_recoverable_failure,
            clock=config.clock,
            suggester=config.suggester,
            desired_disabled_mcp=config.desired_disabled_mcp,
            assistant_api=config.assistant_api,
            before_execution=config.before_execution,
            automation_execution_id=config.automation_execution_id,
            after_execution_close=config.after_execution_close,
            resumed_after_restart=config.resumed_after_restart,
            fork_resume_at=config.fork_resume_at,
            load_mcp_tool_rules=config.load_mcp_tool_rules,
            sandbox=config.sandbox,
            on_sandbox_state=config.on_sandbox_state,
        )
