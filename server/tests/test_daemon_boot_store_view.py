"""Boot materializes the cached runner store view — before the daemon serves any RPC, and only
into a provably host-local ``root()``."""
import asyncio
import logging
import os
from unittest import mock

import pytest

from tests.test_store_view import VIEW

LOCAL = [("/", "ext4")]


def _env(monkeypatch, tmp_path, role, mounts=LOCAL):
    monkeypatch.setenv("VIBERPIT_HOME", str(tmp_path / "root"))
    monkeypatch.setenv("VIBERPIT_CLAUDE_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.setenv("VIBERPIT_DAEMON_ROLE", role)
    from server.ipc import runner_mcp
    from server.obs import logdir
    from viberpit import ledger_journal, store_view as sv
    table = mounts
    monkeypatch.setattr(runner_mcp, "is_shared_dir",
                        lambda path, *, mounts=None: logdir.is_shared_dir(path, mounts=table))
    monkeypatch.setattr(runner_mcp, "_shared_noted", None)
    sv.reset_runner_store_view()
    ledger_journal.reset_runner_journal()
    return sv


def test_boot_materializes_the_cached_view_on_a_worker(tmp_path, monkeypatch):
    sv = _env(monkeypatch, tmp_path, "worker")
    sv.runner_store_view().sync(VIEW, lease_s=60, primary="thready")
    from server.ipc import serve
    from viberpit import paths
    assert serve.boot_materialize_store_view() >= 3
    assert paths.accounts_manifest_path().is_file()


@pytest.mark.parametrize("table", ["shared", "unknown"])
def test_boot_on_a_shared_root_keeps_the_cache_and_writes_nothing(
        tmp_path, monkeypatch, caplog, table):
    """A worker daemon restarting while ``~/.claude-accounts`` is still the primary's sshfs
    mount must not rewrite the primary's files or plant ``.runner-view`` on it."""
    root = tmp_path / "root"
    root.mkdir()
    mounts = ([("/", "ext4"), (os.path.realpath(root), "fuse.sshfs")]
              if table == "shared" else [])
    sv = _env(monkeypatch, tmp_path, "worker", mounts=mounts)
    sv.runner_store_view().sync(VIEW, lease_s=60, primary="thready")
    from server.ipc import serve
    with caplog.at_level(logging.INFO):
        assert serve.boot_materialize_store_view() == 0
    assert list(root.iterdir()) == []
    assert (tmp_path / "creds" / "store-view.json").is_file()
    assert "runner store view cached; root is shared, not materializing" in caplog.text


def test_boot_is_a_no_op_on_the_primary_or_without_a_cache(tmp_path, monkeypatch):
    sv = _env(monkeypatch, tmp_path, "primary")
    sv.runner_store_view().sync(VIEW, lease_s=60, primary="thready")
    from server.ipc import serve
    root = tmp_path / "root"
    assert serve.boot_materialize_store_view() == 0
    assert not root.exists() or not any(root.iterdir())

    sv = _env(monkeypatch, tmp_path / "other", "worker")
    assert serve.boot_materialize_store_view() == 0
    assert not (tmp_path / "other" / "root").exists() or not any((tmp_path / "other" / "root").iterdir())


@pytest.mark.asyncio
async def test_boot_materialize_runs_before_the_lifespan_yields():
    """Uvicorn binds (and the first ``creds_sync`` can materialize) only once the lifespan
    yields; the boot materialize must already be done by then, and before rehydrate reads
    the account files — not racing the first push from the background boot-resume task."""
    from server.ipc import serve
    calls: list[str] = []
    orch = mock.MagicMock()
    for name in ("reap_orphan_clis", "rehydrate", "rearm_background_tasks",
                 "auto_resume_interrupted", "start", "stop"):
        setattr(orch, name, mock.AsyncMock(side_effect=lambda _n=name, *a, **k: calls.append(_n)))
    with mock.patch("server.ipc.serve.build_x11_manager", return_value=object()):
        app, _ = serve.build_daemon(orchestrator=orch)
    with mock.patch("server.ipc.serve.init_db", new=mock.AsyncMock()), \
         mock.patch("server.ipc.serve.boot_materialize_store_view",
                    side_effect=lambda: calls.append("materialize") or 0):
        cm = serve.daemon_lifespan(app, orch)
        await asyncio.wait_for(cm.__aenter__(), timeout=5)
        try:
            assert "materialize" in calls                       # done before the yield
            assert calls.index("materialize") < calls.index("rehydrate")
            await app.state.boot_resume_task
            assert calls.count("materialize") == 1              # not again behind the yield
        finally:
            await cm.__aexit__(None, None, None)
