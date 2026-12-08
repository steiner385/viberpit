# server/tests/test_mcp_auth_manager.py
import asyncio
import pytest
from server import mcp_auth
from server.mcp_auth import McpAuthManager, McpAuthError

class FakeSession:
    def __init__(self, account, cfg_dir, *, url="https://auth/x?state=s", fail=None):
        self.account, self.cfg_dir = account, cfg_dir
        self._url, self._fail = url, fail
        self.terminated = False
        self.submitted = None
        self.abandoned = asyncio.Event()
        self.abandon_reason = "Sign-in timed out — start again."
    async def read_auth_url(self, timeout):
        return self._url
    async def complete(self, redirect_url, timeout):
        self.submitted = redirect_url
        if self._fail:
            raise McpAuthError(self._fail)
    async def watch_abandoned(self):
        await self.abandoned.wait()
        return self.abandon_reason
    def terminate(self):
        self.terminated = True

def make_manager(monkeypatch, tmp_path, *, fail=None, calls=None):
    cfg = tmp_path / "cfg-alice"; cfg.mkdir()
    sess = FakeSession("alice", cfg, fail=fail)
    monkeypatch.setattr(mcp_auth, "merge_mcp_oauth_from_cfg", lambda d, **kw: (calls.append(("merge", d)) or 1) if calls is not None else 1)
    monkeypatch.setattr(mcp_auth, "clear_needs_auth_cache", lambda s: (calls.append(("clear", s)) or ["alice"]) if calls is not None else ["alice"])
    mgr = McpAuthManager(
        session_factory=lambda server, acct, d, key: sess,
        account_picker=lambda server, pref: ("alice", cfg),
    )
    return mgr, sess

@pytest.mark.asyncio
async def test_start_surfaces_auth_url(monkeypatch, tmp_path):
    mgr, sess = make_manager(monkeypatch, tmp_path)
    st = await mgr.start("notion")
    # start returns quickly as 'starting'; wait for URL read.
    for _ in range(50):
        if mgr.status("notion").state == "awaiting_redirect":
            break
        await asyncio.sleep(0.01)
    s = mgr.status("notion")
    assert s.state == "awaiting_redirect"
    assert s.auth_url == "https://auth/x?state=s"
    assert s.server == "notion"

@pytest.mark.asyncio
async def test_submit_redirect_success_merges_and_clears(monkeypatch, tmp_path):
    calls = []
    mgr, sess = make_manager(monkeypatch, tmp_path, calls=calls)
    await mgr.start("notion")
    for _ in range(50):
        if mgr.status("notion").state == "awaiting_redirect": break
        await asyncio.sleep(0.01)
    st = await mgr.submit_redirect("notion", "http://localhost:1/callback?code=abc")
    assert st.state == "success"
    assert sess.submitted == "http://localhost:1/callback?code=abc"
    assert ("merge", sess.cfg_dir) in calls
    # The needs-auth cache is cleared once, in after_login (the on_success follow-through).
    assert ("clear", "notion") not in calls

@pytest.mark.asyncio
async def test_submit_redirect_failure_sets_error(monkeypatch, tmp_path):
    mgr, sess = make_manager(monkeypatch, tmp_path, fail="server rejected code")
    await mgr.start("notion")
    for _ in range(50):
        if mgr.status("notion").state == "awaiting_redirect": break
        await asyncio.sleep(0.01)
    st = await mgr.submit_redirect("notion", "http://localhost/x")
    assert st.state == "error"
    assert "rejected" in (st.message or "")

@pytest.mark.asyncio
async def test_second_start_while_running_raises_busy(monkeypatch, tmp_path):
    mgr, sess = make_manager(monkeypatch, tmp_path)
    await mgr.start("notion")
    with pytest.raises(mcp_auth.McpAuthBusy):
        await mgr.start("railway")

@pytest.mark.asyncio
async def test_cancel_terminates_and_idles(monkeypatch, tmp_path):
    mgr, sess = make_manager(monkeypatch, tmp_path)
    await mgr.start("notion")
    st = await mgr.cancel("notion")
    assert st.state in ("cancelled", "idle")
    assert sess.terminated is True

@pytest.mark.asyncio
async def test_status_scoped_to_active_server(monkeypatch, tmp_path):
    mgr, sess = make_manager(monkeypatch, tmp_path)
    await mgr.start("notion")
    assert mgr.status("railway").state == "idle"  # different server → fresh idle

@pytest.mark.asyncio
async def test_cancel_does_not_clobber_terminal_success(monkeypatch, tmp_path):
    """Finding 1 regression: cancel() must not overwrite an already-terminal state."""
    mgr, sess = make_manager(monkeypatch, tmp_path)
    await mgr.start("notion")
    for _ in range(50):
        if mgr.status("notion").state == "awaiting_redirect":
            break
        await asyncio.sleep(0.01)
    st = await mgr.submit_redirect("notion", "http://localhost/cb?code=ok")
    assert st.state == "success"
    # Now cancel races in after the exchange already succeeded.
    st2 = await mgr.cancel("notion")
    assert st2.state == "success", (
        f"cancel() clobbered terminal success → got {st2.state!r}"
    )


@pytest.mark.asyncio
async def test_read_url_error_surfaces_cli_message(monkeypatch, tmp_path):
    # stdio graceful-degradation: read_auth_url raises McpAuthError with the
    # CLI's verbatim message; the manager lands in error carrying that message.
    cfg = tmp_path / "cfg-alice"; cfg.mkdir()
    class ErrSession:
        account, cfg_dir = "alice", cfg
        async def read_auth_url(self, timeout):
            raise mcp_auth.McpAuthError('"aws-mcp" doesn\'t support OAuth login')
        async def complete(self, u, t): ...
        async def watch_abandoned(self): return None
        def terminate(self): pass
    mgr = McpAuthManager(session_factory=lambda s, a, d, k: ErrSession(),
                         account_picker=lambda s, p: ("alice", cfg))
    await mgr.start("aws-mcp")
    for _ in range(50):
        if mgr.status("aws-mcp").state in mcp_auth.TERMINAL: break
        await asyncio.sleep(0.01)
    s = mgr.status("aws-mcp")
    assert s.state == "error"
    assert "doesn't support OAuth login" in (s.message or "")


async def _to_awaiting(mgr):
    await mgr.start("notion")
    for _ in range(50):
        if mgr.status("notion").state == "awaiting_redirect":
            break
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_on_success_awaited_once_with_known_accounts(monkeypatch, tmp_path):
    mgr, _ = make_manager(monkeypatch, tmp_path)
    seen = []

    async def cb(server, accts):
        seen.append((server, accts))

    mgr._on_success = cb
    monkeypatch.setattr(mcp_auth.accounts, "_anthropic_account_names", lambda: ["alice", "bob"])
    await _to_awaiting(mgr)
    st = await mgr.submit_redirect("notion", "http://localhost:1/callback?code=abc")
    await asyncio.gather(*list(mgr._success_tasks))
    assert st.state == "success"
    assert seen == [("notion", ["alice", "bob"])]
    assert not mgr._success_tasks


@pytest.mark.asyncio
async def test_on_success_raising_leaves_success(monkeypatch, tmp_path, caplog):
    import logging
    mgr, _ = make_manager(monkeypatch, tmp_path)

    async def cb(server, accts):
        raise RuntimeError("boom")

    mgr._on_success = cb
    monkeypatch.setattr(mcp_auth.accounts, "_anthropic_account_names", lambda: [])
    await _to_awaiting(mgr)
    with caplog.at_level(logging.DEBUG, logger="server.mcp_auth"):
        st = await mgr.submit_redirect("notion", "http://localhost:1/callback?code=abc")
        await asyncio.gather(*list(mgr._success_tasks))
    assert st.state == "success"
    assert mgr.status("notion").state == "success"
    assert any("follow-through failed" in r.message and r.levelno == logging.DEBUG
               for r in caplog.records)


@pytest.mark.asyncio
async def test_shutdown_reaps_pending_on_success_task(monkeypatch, tmp_path):
    mgr, _ = make_manager(monkeypatch, tmp_path)
    started = asyncio.Event()

    async def cb(server, accts):
        started.set()
        await asyncio.sleep(60)

    mgr._on_success = cb
    monkeypatch.setattr(mcp_auth.accounts, "_anthropic_account_names", lambda: [])
    await _to_awaiting(mgr)
    await mgr.submit_redirect("notion", "http://localhost:1/callback?code=abc")
    await asyncio.wait_for(started.wait(), 2)
    await mgr.shutdown()
    assert not mgr._success_tasks


@pytest.mark.asyncio
async def test_abandoned_attempt_flips_to_error_without_paste(monkeypatch, tmp_path):
    # The CLI's listener timed out: the attempt's PKCE state is dead, so a pasted
    # redirect can never be redeemed. The state must leave awaiting_redirect.
    mgr, sess = make_manager(monkeypatch, tmp_path)
    await mgr.start("notion")
    for _ in range(50):
        if mgr.status("notion").state == "awaiting_redirect":
            break
        await asyncio.sleep(0.01)
    assert mgr.status("notion").state == "awaiting_redirect"
    sess.abandoned.set()
    for _ in range(50):
        if mgr.status("notion").state == "error":
            break
        await asyncio.sleep(0.01)
    s = mgr.status("notion")
    assert s.state == "error"
    assert s.message == sess.abandon_reason
    assert s.auth_url is None
    assert sess.terminated
    await mgr.shutdown()
