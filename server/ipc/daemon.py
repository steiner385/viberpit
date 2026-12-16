"""The session-daemon ASGI app: unary RPC registry + (Task 3) multiplexed event WS.

Served by uvicorn bound to a Unix socket. No TCP. No app-level auth — the socket's
filesystem permissions are the trust boundary.
"""
import asyncio
import contextlib
import json
import logging
import os
import time
from collections import deque
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from server.ipc import protocol as proto
from viberpit import brand

log = logging.getLogger("server.ipc.daemon")

# Refusals the edge matches by ``err_type`` as an expected outcome (ws.py: the
# stale-ownership banner, ``_worker_start_timed_out``) though they carry no
# ``error_data``. Logging them at WARNING auto-files an issue per attach (#3079).
_EXPECTED_RPC_ERRORS = frozenset({
    "StaleOwnership", "DriverStartTimeout", "PreflightFailed", "AutomationLaunchUncertain",
})


def _is_unknown_session(exc: Exception) -> bool:
    """An unknown-session refusal: the edge maps this ``KeyError`` to a clean 404.

    ``str(KeyError)`` is repr-quoted, so the text starts with a quote character.
    """
    return isinstance(exc, KeyError) and str(exc).lstrip("'\"").startswith("No session with id")


def create_daemon_app() -> FastAPI:
    from server.obs.context import PROC_EPOCH
    import uuid as _uuid
    # Capture a unique epoch at app-creation time. In production this equals
    # PROC_EPOCH (one app per process); the UUID suffix differentiates test
    # instances created within the same process/millisecond. The edge client
    # watches this in /info to detect a daemon restart (seq-reset gap recovery).
    _app_epoch = f"{PROC_EPOCH}-{_uuid.uuid4().hex[:8]}"

    app = FastAPI(title=f"{brand.SLUG}-sessiond")
    app.state.rpc = {}
    # One probe per daemon process so its reachability cache persists across /info polls.
    from server.config import get_settings
    from server.sessions.host_platforms import PlatformProbe, ssh_vm_check
    _platform_probe = PlatformProbe(
        check=lambda _platform: ssh_vm_check(get_settings().windows_vm_ssh_host))
    app.state.platform_probe = _platform_probe
    # Published for RPC handlers that must report the daemon's CURRENT epoch in-band, not
    # just via /info: the wave-3 cursor-catchup coverage probe (ring_covers) returns it so
    # the edge's epoch gate compares against the epoch the daemon reports RIGHT NOW —
    # closing the window where the edge's events-reader is still in reconnect backoff after
    # a restart and its cached epoch is stale-but-non-None (#497 stale-epoch RPC race).
    app.state.epoch = _app_epoch

    # stream_id -> set of connected WebSockets subscribed to it
    app.state.subscribers = {}

    # Per-stream replay ring buffer: (seq, event). Closes the at-attach/reconnect gap —
    # events published before a subscriber connects are kept and replayed on subscribe.
    #
    # Default 8192 (audit W2.1 mitigation, raised from 2048): the wider ring is what makes
    # the wave-3 cursor catch-up (attach.sinceSrcSeq → resumeOk, server/bridge/ws.py) hit
    # instead of falling back to a full disk replay across a longer reconnect gap. Memory
    # trade-off: the ring is PER LIVE STREAM and holds at most _maxlen (seq, event) tuples;
    # at ~1–2 KB per normalized event that is roughly 8–16 MB per busy session at the cap,
    # and far less typically (idle streams hold only their turn tail). Bounded and evicted
    # oldest-first, so it never grows without limit. Override with VIBERPIT_IPC_REPLAY_BUFFER.
    # Entries hold tool results whole (screenshots, file reads), so a busy ring can run
    # well past that estimate; it is freed on archive (release_ring) and permanent delete
    # (evict), so only live sessions pay for it.
    _maxlen = int(os.environ.get("VIBERPIT_IPC_REPLAY_BUFFER", "8192"))
    app.state.buffers = {}   # stream -> deque[(seq, event)]
    app.state.seqs = {}      # stream -> last assigned seq (int)
    # Turn-boundary tracking for in-progress-turn replay: the seq of the current
    # turn's user message, and whether a turn is open. A reconnecting edge resumes
    # from turn_start_seq so the whole in-progress turn replays from the ring.
    app.state.turn_start_seqs = {}   # stream -> seq of the last `user` event
    app.state.turn_open = {}         # stream -> bool
    # Wall-clock start of the open turn (epoch seconds, recorded when its `user`
    # event was published). The edge threads it through ensure_driver → RemoteDriver
    # → replay_window so the incomplete-turn drop only trims the turn that actually
    # IS in progress: the CLI's disk write lags the live stream (MCP fleet boot on
    # resume), so the disk's last user entry can belong to a PREVIOUS, completed
    # turn — dropping that amputates history nothing re-supplies.
    app.state.turn_start_ts = {}     # stream -> float epoch seconds
    # A turn closes on end-of-turn EVENTS, not on a status guess. `turnEnd` (SDK
    # ResultMessage → ev.TurnEnd) is the canonical completion; `turnFailure`
    # (ev.TurnFailure — the recoverable rate_limit/auth_401/turn_dropped settle) is
    # the failure completion. `_TURN_END_EVENTS` names them.
    _TURN_END_EVENTS = {"turnEnd", "turnFailure"}
    # Fallback ONLY: the drain's exception path settles to a terminal status WITHOUT
    # emitting a turnEnd (TurnEnd is produced solely from the SDK ResultMessage during
    # a normal receive), so a `status` in this set is the only close signal there.
    # `idle` is deliberately EXCLUDED: derive_status returns it only as the never-ran
    # sentinel (turns_completed == 0), and recovery/reset paths (interrupt of the first
    # turn, a rehydrated/rebuilt driver) emit it mid-flight — closing on it would drop
    # the resume anchor and null turn_started_at, re-enabling the #482 amputation.
    _TERMINAL_STATUSES = {"done", "complete", "needs_attention"}
    # Per-stream observability (issue #185): the ring buffer drops its oldest entry on
    # every event past the cap — that's NORMAL for live delivery, so it must NOT log per
    # event. We count instead. `dropped` only matters as a precursor to a RECONNECT GAP
    # (a subscriber resuming from a seq older than the oldest retained entry), which IS
    # signalled explicitly on subscribe.
    app.state.stats = {}     # stream -> {"published", "dropped", "high_water"}

    def _stat(stream: str) -> dict:
        s = app.state.stats.get(stream)
        if s is None:
            s = app.state.stats[stream] = {"published": 0, "dropped": 0, "high_water": 0}
        return s

    def buffer_stats() -> dict:
        # Snapshot copy so callers can't mutate internal counters.
        return {k: dict(v) for k, v in app.state.stats.items()}

    app.state.buffer_stats = buffer_stats

    def head_seq(stream: str) -> int:
        return app.state.seqs.get(stream, -1)

    app.state.head_seq = head_seq

    def _turn_ring_replayable(stream: str) -> bool:
        """True iff a turn is open AND the ring still retains its ``user`` event.

        The three accessors below are the ensure_driver snapshot's promise to the
        edge: "the ring re-supplies the whole open turn, so you may DROP it from
        the disk replay (drop_incomplete_turn) and anchor your subscription at
        turn_start_seq - 1". The ring is a bounded deque that evicts oldest-first,
        so a turn LONGER than the ring evicts its own head and the promise goes
        false: the drop then amputates history nothing re-supplies — for a
        one-prompt autonomous session (a single agentic mega-turn, the last real
        UserMessage sits at the top of the file) that is the ENTIRE transcript,
        rendered as a bare "Beginning of session" on every reload. And the
        turn-start anchor predating the ring's oldest entry raises the subscribe
        GAP, whose heal (detach+attach → disk replay) re-runs the same amputating
        drop — a loop that can never recover.

        Retained iff ``oldest <= turn_start_seq`` — the complement of the
        subscribe-time GAP test (``since + 1 < oldest`` at since = turn_start_seq
        - 1), so this gate and the real subscribe can never disagree. While a
        turn is open this is equivalent to ``ring_covers(stream, turn_start_seq
        - 1)`` (that helper accepts the first turn's -1 anchor as "from stream
        start"); kept separate because this gate also owns the turn_open check.

        Only the READ accessors degrade; the publish-time turn state stays open
        so the real turnEnd / turnFailure / terminal status still closes it."""
        if not app.state.turn_open.get(stream):
            return False
        buf = app.state.buffers.get(stream)
        if not buf:
            return False
        return buf[0][0] <= app.state.turn_start_seqs.get(stream, 0)

    def turn_open_for(stream: str) -> bool:
        # Ring-coverage gated (see _turn_ring_replayable): once the open turn has
        # outgrown the ring, report it closed for re-supply purposes so the edge
        # replays the FULL disk transcript instead of dropping the turn. Cost of
        # the degraded shape: the in-flight message's not-yet-flushed tail is
        # absent until the CLI flushes it — vs. total transcript loss.
        return _turn_ring_replayable(stream)

    app.state.turn_open_for = turn_open_for

    def turn_started_at(stream: str) -> float | None:
        # Meaningful only while the turn is open AND ring-replayable. turn_open is
        # flipped False by an end-of-turn EVENT (turnEnd / turnFailure) AND by a
        # terminal status arriving without one (drain exception path) — gate on it
        # rather than on the raw ts so a settled turn can't leak its stale start
        # time, and a transient mid-turn `idle` (no longer a close condition)
        # can't null a still-open turn's start. The ring gate keeps this None
        # whenever turn_open_for reports False — the pair feeds ws.py's
        # drop_incomplete/trim as one snapshot and must degrade together
        # (turn_started_at=None alone re-enables the positional #482 amputation).
        if _turn_ring_replayable(stream):
            return app.state.turn_start_ts.get(stream)
        return None

    app.state.turn_started_at = turn_started_at

    def resume_since(stream: str) -> int | None:
        # While a turn is open and still ring-replayable, resume from just before
        # its user message so the whole in-progress turn replays from the ring;
        # otherwise from-now (disk has the rest — and once the turn has outgrown
        # the ring, a turn-start anchor would predate the ring's oldest entry and
        # GAP on subscribe, forcing the client's unwinnable disk-resync loop).
        if _turn_ring_replayable(stream):
            return app.state.turn_start_seqs.get(stream, 0) - 1
        return head_seq(stream)

    app.state.resume_since = resume_since

    def ring_covers(stream: str, since: int | None) -> bool:
        """True when a live subscribe at ``since`` would replay the whole tail from the
        ring WITHOUT a GAP — i.e. the daemon can resume this stream from ``since`` with no
        data loss. This is the coverage probe the edge runs BEFORE committing to the
        wave-3 cursor catch-up (server/bridge/ws.py): deciding first means a not-covered
        cursor never leaves a half-sent ``resumeOk`` on the wire (the airtight-fallback
        requirement).

        Covered iff the anchor sits inside the retained window:
          * ``since + 1 >= oldest`` — mirrors the EXACT subscribe-time GAP test
            (``since + 1 < oldest`` ⇒ evicted ⇒ GAP), so the probe and the real subscribe
            can never disagree; and
          * ``since <= head`` — the anchor is not AHEAD of what this daemon has produced.
            A browser srcSeq cursor can only exceed head after a daemon restart (the seq
            space is per-process and resets to 0); its stale high cursor must never be
            treated as covered by the fresh low ring. (The browser also flips its
            srcContiguous flag on the post-restart srcSeq jump — this is the server-side
            belt to that suspenders.)

        ``since = -1`` means "from the very beginning of the stream" — the open-turn
        resupply anchor of a FIRST-turn session (``resume_since = turn_start_seq - 1``
        with the user event at seq 0). It is covered iff the ring still retains seq 0
        (nothing ever evicted) — the same ``oldest - 1 <= since`` formula. A browser
        catch-up cursor is never negative, so the wave-3 path is unaffected.

        A fresh anchor (``since`` None or < -1) is never a resume anchor, and an
        empty/absent ring can guarantee nothing → both return False (full disk replay)."""
        buf = app.state.buffers.get(stream)
        if not buf or since is None or since < -1:
            return False
        oldest_seq = buf[0][0]
        head = app.state.seqs.get(stream, -1)
        return oldest_seq - 1 <= since <= head

    app.state.ring_covers = ring_covers

    def ring_tail(stream: str, since: int | None) -> dict:
        """One-shot snapshot of the retained ring events AFTER ``since`` (seq in
        ``(since, head]``), for the wave-3 cursor catch-up.

        Why a snapshot RPC and not just a re-subscribe at ``since``: the edge's shared
        DaemonClient keeps ONE daemon subscription PER STREAM (server/ipc/client.py) — a
        re-subscribe by a healing/reconnecting viewer joins the existing fan-out and its
        ``since`` is IGNORED, so it would never replay the missed tail (and a naive
        since-override would leave the client falsely told it caught up). Instead the edge
        replays this snapshot then continues on the shared live fan-out, deduping the
        overlap by seq (RemoteDriver.events()). ``head`` lets that dedup know where the
        snapshot ends. Not covered ⇒ empty snapshot; the edge falls back to a disk replay."""
        head = app.state.seqs.get(stream, -1)
        if not ring_covers(stream, since):
            return {"covered": False, "events": [], "head": head}
        buf = app.state.buffers.get(stream) or ()
        events = [{"seq": s, "event": e} for (s, e) in buf if since is None or s > since]
        return {"covered": True, "events": events, "head": head}

    app.state.ring_tail = ring_tail

    def release_ring(stream: str) -> None:
        """Free a stream's replay ring and turn state but KEEP its seq counter (#2891).

        For archive: the session can come back (unarchive), and the edge's cursors
        (RemoteDriver's seq dedup, the browser's ``attach.sinceSrcSeq``) still hold
        seqs from before. Restarting the seq space at 0 would make every new event
        look like an already-seen overlap. Keeping ``seqs`` means a revived stream
        resumes at ``head + 1`` and the empty ring makes ``ring_covers`` /
        ``resume_since`` answer "not covered / from head" → a disk replay, which has
        the archived history. One int per stream is all that is retained."""
        app.state.buffers.pop(stream, None)
        app.state.stats.pop(stream, None)
        app.state.turn_start_seqs.pop(stream, None)
        app.state.turn_open.pop(stream, None)
        app.state.turn_start_ts.pop(stream, None)

    app.state.release_ring = release_ring

    def evict(stream: str) -> None:
        # Permanent delete: the stream can never come back, so drop the seq too.
        release_ring(stream)
        app.state.seqs.pop(stream, None)

    app.state.evict = evict

    # Per-subscriber send decoupling (issue #185). Sending inline with `await
    # ws.send_text` let one slow edge consumer block `publish` → the per-session pump
    # stopped draining the unbounded driver._out → memory growth + ring-buffer floods.
    # Each connection now has a bounded send queue drained by its own writer task;
    # `publish` enqueues non-blocking and drops a subscriber whose queue overflows (it
    # reconnects and replays from `since`). Source events are never dropped.
    #
    # INVARIANT: the send queue MUST be able to hold a full ring replay plus a burst of
    # live events. On a fresh subscribe the `/events` handler replays the entire ring
    # SYNCHRONOUSLY (the `for seq, event in buf` loop below has no await, so the writer
    # task cannot drain mid-replay). If the ring (`_maxlen`) is deeper than the queue,
    # the replay overflows → `_enqueue` calls `drop_subscriber` → the writer is cancelled
    # before it flushes a single frame → the socket closes → the edge reconnects and
    # re-subscribes with the SAME `since` (it received zero events, so its watermark never
    # advanced) → replays the same backlog → overflows again: a non-converging reconnect
    # storm that starves ALL live forwarding. This regressed when `_maxlen` was raised to
    # 8192 (audit W2.1) while this default stayed 1024. Floor the queue above the ring so a
    # full replay always fits; the env override can only raise it, never break the invariant.
    # In remote mode there is exactly one `/events` consumer (the edge reader), so the
    # larger queue is negligible memory.
    _sendq_max = max(
        int(os.environ.get("VIBERPIT_IPC_SEND_QUEUE", "1024")),
        _maxlen + 1024,  # ring depth + one live burst of headroom
    )
    app.state.replay_maxlen = _maxlen   # exposed for the invariant test + ops visibility
    app.state.sendq_max = _sendq_max
    app.state.sendq = {}     # ws -> bounded asyncio.Queue[str] (per-connection buffer)
    app.state.writers = {}   # ws -> writer Task draining sendq to ws.send_text

    def _detach(ws):
        """Remove a connection from every stream's subscriber set and its send queue.
        Idempotent; returns its writer task (if any) without cancelling it."""
        for subs in app.state.subscribers.values():
            subs.discard(ws)
        app.state.sendq.pop(ws, None)
        return app.state.writers.pop(ws, None)

    def drop_subscriber(ws) -> None:
        """Detach a too-slow / dead connection and stop its writer. The writer's
        finally closes the socket; the edge reconnects and replays from `since`."""
        t = _detach(ws)
        if t is not None and not t.done():
            t.cancel()

    app.state.drop_subscriber = drop_subscriber

    def _enqueue(ws, text: str) -> bool:
        """Non-blocking hand-off to a subscriber's writer. Returns False (and drops the
        subscriber) when its bounded queue is full — i.e. it can't keep up."""
        q = app.state.sendq.get(ws)
        if q is None:
            return False
        try:
            q.put_nowait(text)
            return True
        except asyncio.QueueFull:
            drop_subscriber(ws)
            return False

    async def publish(stream: str, event: dict) -> None:
        seq = app.state.seqs.get(stream, -1) + 1
        app.state.seqs[stream] = seq
        buf = app.state.buffers.get(stream)
        if buf is None:
            buf = app.state.buffers[stream] = deque(maxlen=_maxlen)
        st = _stat(stream)
        st["published"] += 1
        if len(buf) == buf.maxlen:
            # Benign ring eviction — count it, don't flood the log (issue #185).
            st["dropped"] += 1
        buf.append((seq, event))
        etype = event.get("type")
        if etype == "user":
            app.state.turn_start_seqs[stream] = seq
            app.state.turn_open[stream] = True
            app.state.turn_start_ts[stream] = time.time()
        elif etype in _TURN_END_EVENTS:
            app.state.turn_open[stream] = False
        elif etype == "status" and event.get("state") in _TERMINAL_STATUSES:
            app.state.turn_open[stream] = False
        if len(buf) > st["high_water"]:
            st["high_water"] = len(buf)
        frame_text = _dumps(proto.event_frame(stream, event, seq))
        for ws in list(app.state.subscribers.get(stream, ())):
            if not _enqueue(ws, frame_text):
                # Slow/dead subscriber — count the drop so operators can spot a
                # consumer that can't keep up (issue #185).
                st["dropped_subscribers"] = st.get("dropped_subscribers", 0) + 1

    app.state.publish = publish

    @app.post("/rpc/{method}")
    async def rpc(method: str, request: Request) -> JSONResponse:
        fn = app.state.rpc.get(method)
        if fn is None:
            return JSONResponse(
                {"error": {"type": "UnknownMethod", "message": method}}, status_code=404)
        params = await request.json() if await request.body() else {}
        try:
            result = await fn(params)
            return JSONResponse({"result": result})
        except Exception as exc:  # surface handler errors as an envelope
            # Every refusal used to leave only "500" in the journal (2026-10-08: a
            # create failed on both hosts and nothing said why). Typed refusals the
            # edge reconstructs (they carry error_data) are expected — INFO; anything
            # else is a handler defect — WARNING with the traceback.
            if (getattr(exc, "error_data", None) is not None
                    or type(exc).__name__ in _EXPECTED_RPC_ERRORS
                    or _is_unknown_session(exc)):
                log.info("rpc.error method=%s type=%s message=%s",
                         method, type(exc).__name__, exc)
            else:
                log.warning("rpc.error method=%s type=%s message=%s",
                            method, type(exc).__name__, exc, exc_info=True)
            err = {"type": type(exc).__name__, "message": str(exc)}
            # A typed exception can carry structured state the edge needs (e.g.
            # AllAccountsBusy.earliest_reset); ``error_data`` rides the envelope so
            # the remote client can faithfully reconstruct the original exception.
            data = getattr(exc, "error_data", None)
            if data is not None:
                err["data"] = data
            return JSONResponse({"error": err}, status_code=500)

    @app.websocket("/events")
    async def events(ws: WebSocket) -> None:
        await ws.accept()
        mine: set[str] = set()
        # One bounded queue + writer task per connection. The writer is the sole caller
        # of ws.send_text, so replay and live frames never race a concurrent send.
        sendq: asyncio.Queue = asyncio.Queue(maxsize=_sendq_max)
        app.state.sendq[ws] = sendq

        async def _writer() -> None:
            try:
                while True:
                    text = await sendq.get()
                    await ws.send_text(text)
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 — peer gone / send failed → tear down
                pass
            finally:
                _detach(ws)
                with contextlib.suppress(Exception):
                    await ws.close()

        app.state.writers[ws] = asyncio.create_task(_writer())
        try:
            while True:
                frame = _loads(await ws.receive_text())
                stream = frame.get("stream")
                if frame.get("type") == proto.SUBSCRIBE and stream:
                    app.state.subscribers.setdefault(stream, set()).add(ws)
                    mine.add(stream)
                    since = frame.get("since")
                    buf = app.state.buffers.get(stream)
                    if buf:
                        # Reconnect-gap detection (issue #185): a resume anchor (since >= 0)
                        # that predates the oldest retained event means the in-between events
                        # were evicted from the ring and CANNOT be replayed from memory. That
                        # was previously silent — the edge would resume mid-stream and look
                        # wedged/desynced. Signal it explicitly so the edge resyncs from disk.
                        oldest_seq = buf[0][0]
                        if since is not None and since >= 0 and since + 1 < oldest_seq:
                            lost = oldest_seq - (since + 1)
                            log.warning(
                                "ipc: replay gap stream=%s since=%d oldest=%d lost=%d "
                                "— edge must resync from disk", stream, since, oldest_seq, lost)
                            _enqueue(ws, _dumps(
                                proto.gap_frame(stream, lost=lost, oldest=oldest_seq)))
                        for seq, event in list(buf):
                            if since is None or seq > since:
                                _enqueue(ws, _dumps(proto.event_frame(stream, event, seq)))
                elif frame.get("type") == proto.UNSUBSCRIBE and stream:
                    app.state.subscribers.get(stream, set()).discard(ws)
                    mine.discard(stream)
        except WebSocketDisconnect:
            pass
        finally:
            for stream in mine:
                app.state.subscribers.get(stream, set()).discard(ws)
            drop_subscriber(ws)

    @app.get("/info")
    async def info() -> dict:
        from server.sessions.display_bridge import DISPLAY_BRIDGE_INFO_KEY
        from server.sessions.host_engines import ENGINES_INFO_KEY, build_engines_info
        from server.sessions.host_platforms import (
            PLATFORMS_INFO_KEY, build_platforms_info, configured_platforms)
        from server.version import checkout_git_sha, running_git_sha
        orch = getattr(app.state, "orchestrator", None)
        active = await _owned_active_count(orch)
        admitted_over_cap = await _admitted_over_cap_count(orch)
        # The engine advertisement the edge's dispatch gate reads. Derived from the
        # Codex manager's own availability verdict rather than re-probed here, so
        # "may I run Codex?" has exactly one answer per runner. Absent on a daemon
        # older than this change — the edge reads that as legacy Claude-only.
        engines = build_engines_info(
            getattr(getattr(orch, "_codex", None), "availability", None))
        # Absent on a daemon older than this change — the edge reads that as Linux only.
        platforms = build_platforms_info(await _platform_probe.advertised(
            configured_platforms(get_settings().host_platforms)))
        # Which sources may draw on this desktop, and which bridges are up. None when the
        # daemon runs no bridge (kill switch off, or no native display).
        bridge = getattr(app.state, "display_bridge", None)
        return {"sha": running_git_sha(), "checkoutSha": checkout_git_sha(),
                "protocol": proto.PROTOCOL_VERSION, ENGINES_INFO_KEY: engines,
                PLATFORMS_INFO_KEY: platforms,
                DISPLAY_BRIDGE_INFO_KEY: bridge.info() if bridge is not None else None,
                proto.CAPABILITIES_INFO_KEY: list(proto.DAEMON_CAPABILITIES),
                "epoch": _app_epoch, **_capacity_snapshot(active),
                "admittedOverCap": admitted_over_cap}

    @app.get("/healthz")
    async def healthz() -> dict:
        from server.version import running_git_sha
        # Include per-stream replay-buffer stats (issue #185) so operators can spot the
        # streams that flood the ring (high dropped count) — the population that risks a
        # reconnect gap — without grepping logs.
        return {"status": "ok", "sha": running_git_sha(), "buffers": app.state.buffer_stats()}

    register_rpc(app, "ping", _ping)
    register_rpc(app, "start_demo", _make_start_demo(app))
    register_rpc(app, "echo", _make_echo(app))
    register_rpc(app, "close_events_connections", _make_close_events_connections(app))
    return app


async def _ping(params: dict) -> dict:
    return {"pong": True}


def _read_mem_available_mb() -> int | None:
    """MemAvailable from /proc/meminfo, in MiB. None if unreadable.

    MemAvailable (not MemFree) is the kernel's own estimate of what a new
    workload can actually claim — which is the question dispatch is asking.
    """
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except Exception:  # pragma: no cover — unreadable /proc must not break /info
        return None
    return None


async def _admitted_over_cap_count(orch) -> int:
    """Sessions an override (resume, "Start now") admitted past this daemon's cap, for
    /info (#3255, #3358). Never raises, and degrades DOWNWARD to 0: reporting too few
    leaves the alarm's WARNING in place, which is the status quo; reporting too many
    would hide a real fault."""
    if orch is None:
        return 0
    try:
        return await orch.admitted_over_cap_count()
    except Exception:
        log.warning("/info: admitted-over-cap count failed — reporting 0", exc_info=True)
        return 0


async def _owned_active_count(orch) -> int:
    """Capacity slots occupied on THIS daemon, for /info. Never raises.

    This used to be ``len(orch._records)`` — every record, of every status, and on the
    primary of every host, because the primary holds the whole fleet's rows for the
    dashboard (#852). The fleet ranker drops a host on
    ``active_sessions >= max_sessions``, so that over-count took the host out of
    dispatch permanently and silently: on 2026-09-09 dobby published 11 against a cap
    of 6 while running a single driver, and every launch failed with "no enabled,
    healthy host with capacity".

    Degrades like every other /info field rather than taking the endpoint down — but
    degrades DOWNWARD, to the process-local count and then to 0. Reporting too FEW
    slots costs at worst one over-scheduled session, which the local admission gate
    still catches; reporting too many is what removes the host from the fleet.
    """
    if orch is None:
        return 0
    try:
        return await orch.owned_active_session_count()
    except Exception:
        log.warning("/info: owned session count failed — falling back", exc_info=True)
    try:
        return orch._active_session_count()
    except Exception:
        log.warning("/info: local session count failed — reporting 0", exc_info=True)
        return 0


def _usable_cpu_count() -> int | None:
    """CPUs this process may run on — the denominator for ``loadAvg``. Affinity, not
    the machine total, so a cpuset-confined daemon is not credited with cores it
    cannot use. None when neither source answers."""
    try:
        return len(os.sched_getaffinity(0)) or None
    except (AttributeError, OSError):
        return os.cpu_count()


def _capacity_snapshot(active_sessions: int) -> dict:
    """Capacity fields for /info. Every value degrades to None, never raises."""
    try:
        load: float | None = float(os.getloadavg()[0])
    except Exception:  # pragma: no cover
        load = None
    return {
        "loadAvg": load,
        "cpuCount": _usable_cpu_count(),
        "memAvailableMb": _read_mem_available_mb(),
        "activeSessions": active_sessions,
    }


def register_rpc(app: FastAPI, name: str, fn) -> None:
    """Register an `async def fn(params: dict) -> dict` handler under `name`."""
    app.state.rpc[name] = fn


def _dumps(obj: dict) -> str:
    return json.dumps(obj, separators=(",", ":"))


def _loads(raw: str) -> dict:
    return json.loads(raw)


def _make_start_demo(app: FastAPI):
    async def start_demo(params: dict) -> dict:
        stream, n = params["stream"], int(params["n"])
        for i in range(n):
            await app.state.publish(stream, {"type": "tick", "i": i})
        return {"emitted": n}
    return start_demo


def _make_echo(app: FastAPI):
    async def echo(params: dict) -> dict:
        await app.state.publish(params["stream"], {"type": "echo", "text": params["text"]})
        return {"ok": True}
    return echo


def _make_close_events_connections(app: FastAPI):
    async def close_events_connections(params: dict) -> dict:
        """Cancel all active /events writer tasks so the daemon can shut down quickly.

        The edge holds a long-lived /events WebSocket that keeps uvicorn's graceful
        shutdown waiting ~45s while connections drain. Cancelling the writers here
        closes those sockets before SIGTERM arrives; uvicorn then sees no active
        connections and exits immediately. Called by the deploy controller just before
        restarting the daemon (issue #740).
        """
        n = 0
        for task in list(app.state.writers.values()):
            if not task.done():
                task.cancel()
                n += 1
        return {"closed": n}
    return close_events_connections
