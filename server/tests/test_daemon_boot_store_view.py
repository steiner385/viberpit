"""Boot materializes the cached runner store view before sessions resume."""
from tests.test_store_view import VIEW


def _env(monkeypatch, tmp_path, role):
    monkeypatch.setenv("VIBERPIT_HOME", str(tmp_path / "root"))
    monkeypatch.setenv("VIBERPIT_CLAUDE_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.setenv("VIBERPIT_DAEMON_ROLE", role)
    from viberpit import ledger_journal, store_view as sv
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
