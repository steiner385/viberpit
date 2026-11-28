"""Daemon-side x11 RPCs: native-display health and "Open a browser".

Mirrors orchestrator_rpc.py — x11 knowledge stays out of the generic transport
(daemon.py). The edge reaches these over the IPC transport.
"""
from server.ipc.daemon import register_rpc


def register_x11(app, x11, orchestrator=None) -> None:
    """Register the x11 RPCs against `x11` (may be None).

    `orchestrator` owns the native-vs-virtual branch for "Open a browser"; when it is
    absent (older callers, unit tests) the RPC keeps the virtual-only behaviour."""

    async def x11_metrics(params: dict) -> dict:
        # The native-desktop health rides this existing RPC (no new surface): the
        # daemon owns the NativeDisplay, the edge relays it on /api/x11/metrics (not /healthz: unauthenticated).
        native = getattr(orchestrator, "_native", None)
        if native is not None:
            await native.refresh()
        return {**(x11.metrics() if x11 is not None else {"enabled": False}),
                "nativeDisplay": native.metrics() if native is not None else None}

    async def x11_open_browser(params: dict) -> dict:
        session_id = params["session_id"]
        # An orchestrator is present ⇒ it owns the native/virtual branch. The
        # hasattr() guard this replaced was dead weight that could only ever hide a
        # real regression: SessionOrchestrator.open_browser is part of the contract,
        # so a missing attribute means a broken build, not a legacy shape to fall
        # back from. The x11-only path below is for a daemon with no orchestrator.
        if orchestrator is not None:
            return await orchestrator.open_browser(session_id, params.get("url"))
        if x11 is None or x11.display_for(session_id) is None:
            return {"ok": False, "reason": "no_display"}
        ok = await x11.launch_browser(session_id, params.get("url"))
        return {"ok": bool(ok), "reason": None if ok else "cap"}

    register_rpc(app, "x11_metrics", x11_metrics)
    register_rpc(app, "x11_open_browser", x11_open_browser)
