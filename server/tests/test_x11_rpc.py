"""Daemon-side x11 surface: RPC handlers."""
import pytest

from server.ipc.daemon import create_daemon_app
from server.ipc.x11_rpc import register_x11


class _Spec:  # truthy stand-in for a DisplaySpec
    pass


class _FakeX11:
    def __init__(self, *, has_display, launch_ok=True):
        self._has = has_display
        self._launch_ok = launch_ok
        self.launched = []

    def display_for(self, sid):
        return _Spec() if self._has else None

    def metrics(self):
        return {"displays_allocated": 1}

    async def launch_browser(self, sid, url):
        self.launched.append((sid, url))
        return self._launch_ok


def _app(x11):
    app = create_daemon_app()
    register_x11(app, x11)
    return app


@pytest.mark.asyncio
async def test_x11_metrics_rpc_returns_manager_metrics():
    x11 = _FakeX11(has_display=True)
    app = _app(x11)
    result = await app.state.rpc["x11_metrics"]({})
    assert result["displays_allocated"] == 1


@pytest.mark.asyncio
async def test_x11_open_browser_rpc():
    x11 = _FakeX11(has_display=True, launch_ok=True)
    app = _app(x11)
    ok = await app.state.rpc["x11_open_browser"]({"session_id": "S", "url": "https://x"})
    assert ok == {"ok": True, "reason": None}
    assert x11.launched == [("S", "https://x")]

    no = await _app(_FakeX11(has_display=False)).state.rpc["x11_open_browser"]({"session_id": "S"})
    assert no == {"ok": False, "reason": "no_display"}


def test_x11_metrics_rpc_carries_native_display_health():
    from types import SimpleNamespace

    class _Native:
        async def refresh(self): ...
        def metrics(self):
            return {"display": ":0", "available": False, "kind": None,
                    "reason": "cookie_missing", "browsers": 0}

    app = create_daemon_app()
    register_x11(app, _FakeX11(has_display=True), orchestrator=SimpleNamespace(_native=_Native()))
    import asyncio
    out = asyncio.run(app.state.rpc["x11_metrics"]({}))
    assert out["nativeDisplay"]["reason"] == "cookie_missing"
    assert out["displays_allocated"] == 1
