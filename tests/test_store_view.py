import json
import os

import pytest

from tests.helpers import temp_env


def _manifest() -> dict:
    """A real manifest dict, so ``load_manifest`` round-trips it."""
    with temp_env():
        from viberpit import account_registry
        account_registry.register_account("a", "anthropic")
        return account_registry.load_manifest().to_dict()


def _view() -> dict:
    return {"manifest": _manifest(),
            "config": {"usage_cache_ttl_sec": 60},
            "ledger": {"a": {"status": "ok"}},
            "claude_json": {"a": {"oauthAccount": {"emailAddress": "a@x"}}},
            "claude_shared": {"mcpServers": {}},
            "mcp_clients": {"https://issuer/": {"client_id": "c"}}}


VIEW = _view()


def test_digest_is_canonical_and_ignores_key_order():
    from viberpit import store_view as sv
    a = dict(VIEW)
    b = {k: VIEW[k] for k in reversed(list(VIEW))}
    assert sv.digest(a) == sv.digest(b) and len(sv.digest(a)) == 64
    assert sv.digest({**a, "digest": "x"}) == sv.digest(a)


def test_sync_persists_0600_and_reports_digest(tmp_path):
    from viberpit import store_view as sv
    s = sv.StoreViewStore(tmp_path)
    assert s.is_stale() and s.view() is None
    d = s.sync(VIEW, lease_s=120, now=10.0)
    assert d == sv.digest(VIEW) == s.held_digest()
    assert oct(os.stat(tmp_path / "store-view.json").st_mode)[-3:] == "600"
    assert not s.is_stale(now=100.0) and s.is_stale(now=131.0)
    assert sv.StoreViewStore(tmp_path).view() == VIEW   # restart-safe


def test_sync_drops_a_wire_digest_and_computes_its_own(tmp_path):
    from viberpit import store_view as sv
    s = sv.StoreViewStore(tmp_path)
    assert s.sync({**VIEW, "digest": "bogus"}, lease_s=60) == sv.digest(VIEW)
    assert "digest" not in s.view()


def test_sync_rejects_a_malformed_view(tmp_path):
    from viberpit import store_view as sv
    with pytest.raises(ValueError):
        sv.StoreViewStore(tmp_path).sync({"manifest": {}}, lease_s=60)
    with pytest.raises(ValueError):
        sv.StoreViewStore(tmp_path).sync({**VIEW, "config": []}, lease_s=60)


def test_materialize_writes_the_real_files_and_the_sentinel(tmp_path):
    with temp_env():
        from viberpit import store_view as sv, paths, fleet_role, ledger, account_registry
        (paths.ensure_root() / "store").mkdir(exist_ok=True)
        paths.store_claude_json_path("gone").write_text("{}")
        s = sv.StoreViewStore(tmp_path)
        s.sync(VIEW, lease_s=60, primary="thready")
        written = s.materialize()
        assert set(written) >= {"accounts.json", "config.json", "ledger.json",
                                "store/a.claude.json", "store/claude.shared.json",
                                "store/mcp.clients.json"}
        assert json.loads(paths.config_path().read_text()) == VIEW["config"]
        assert ledger.read_ledger()["accounts"] == VIEW["ledger"]
        assert account_registry.load_manifest().to_dict()["accounts"]["a"]["provider"] == "anthropic"
        assert not paths.store_claude_json_path("gone").exists()
        assert fleet_role.sentinel_path().is_file()
        assert json.loads(fleet_role.sentinel_path().read_text())["primary"] == "thready"
        assert s.materialize() == []   # unchanged bytes: no rewrite
        assert not any(p.name.endswith(".cred.json") for p in paths.store_dir().iterdir())
        for p in (paths.config_path(), paths.store_claude_json_path("a")):
            assert oct(os.stat(p).st_mode)[-3:] == "600"
        assert oct(os.stat(paths.store_dir()).st_mode)[-3:] == "700"


def test_materialize_before_any_sync_is_a_noop(tmp_path):
    with temp_env():
        from viberpit import store_view as sv, fleet_role
        assert sv.StoreViewStore(tmp_path).materialize() == []
        assert not fleet_role.sentinel_path().exists()


def test_materialize_replays_onto_the_ledger(tmp_path):
    with temp_env():
        from viberpit import store_view as sv, ledger
        s = sv.StoreViewStore(tmp_path)
        s.sync(VIEW, lease_s=60)
        s.materialize(replay=lambda led: led["accounts"]["a"].__setitem__("reservationUntil", 99.0))
        assert ledger.read_ledger()["accounts"]["a"]["reservationUntil"] == 99.0


def test_runner_store_view_singleton_and_reset():
    from viberpit import store_view as sv
    with temp_env():
        os.environ["VIBERPIT_CLAUDE_CREDS_DIR"] = str(os.path.join(os.environ["VIBERPIT_HOME"], "st"))
        try:
            sv.reset_runner_store_view()
            assert sv.runner_store_view() is sv.runner_store_view()
            first = sv.runner_store_view()
            sv.reset_runner_store_view()
            assert sv.runner_store_view() is not first
        finally:
            os.environ.pop("VIBERPIT_CLAUDE_CREDS_DIR")
            sv.reset_runner_store_view()


@pytest.mark.parametrize("bad", ["../../x", "a/b", "", ".hid", "a..b", "a\\b", "a\0b", "not-in-manifest"])
def test_sync_rejects_a_claude_json_key_that_is_not_a_manifest_account(tmp_path, bad):
    from viberpit import store_view as sv
    s = sv.StoreViewStore(tmp_path)
    with pytest.raises(ValueError):
        s.sync({**VIEW, "claude_json": {**VIEW["claude_json"], bad: {}}}, lease_s=60)
    assert s.view() is None and not (tmp_path / "store-view.json").exists()


def test_renew_extends_the_lease_only_for_the_held_digest(tmp_path):
    from viberpit import store_view as sv
    s = sv.StoreViewStore(tmp_path)
    assert s.renew(sv.digest(VIEW), 60, now=1.0) is False          # nothing held yet
    s.sync(VIEW, lease_s=60, now=1000.0)
    assert s.is_stale(now=1100.0)
    assert s.renew("0" * 64, 60, now=1090.0) is False              # a different view
    assert s.synced_at() == 1000.0
    assert s.renew(sv.digest(VIEW), 60, now=1090.0) is True
    assert s.synced_at() == 1090.0 and not s.is_stale(now=1100.0)
    assert sv.StoreViewStore(tmp_path).synced_at() == 1090.0       # persisted


def test_materialize_waits_for_a_locked_ledger_holder_and_lands_last(tmp_path):
    """A read-only ``locked_ledger`` body rewrites the file with what it read. Unserialized,
    a holder that read before a materialize put the pre-view ledger back (and digest gating
    meant the view was not re-sent). The ledger replace takes the same flock, so it waits
    for the holder and the view is what ends up on disk."""
    import threading
    with temp_env():
        from viberpit import ledger, store_view as sv
        with ledger.locked_ledger() as led:
            led["accounts"]["a"] = {"status": "needs-reauth"}       # the pre-view ledger
        s = sv.StoreViewStore(tmp_path)
        s.sync(VIEW, lease_s=60)
        holding, release = threading.Event(), threading.Event()

        def holder():
            with ledger.locked_ledger():
                holding.set()
                release.wait(5)

        t = threading.Thread(target=holder)
        t.start()
        assert holding.wait(5)
        m = threading.Thread(target=s.materialize)
        m.start()
        m.join(0.3)
        assert m.is_alive()                                         # blocked on the flock
        release.set()
        t.join(5)
        m.join(5)
        assert not m.is_alive()
        assert ledger.read_ledger()["accounts"] == VIEW["ledger"]


def test_replace_accounts_locked_never_journals_on_a_worker(tmp_path, monkeypatch):
    with temp_env():
        monkeypatch.setenv("VIBERPIT_DAEMON_ROLE", "worker")
        monkeypatch.setenv("VIBERPIT_CLAUDE_CREDS_DIR", str(tmp_path))
        from viberpit import ledger, ledger_journal
        ledger_journal.reset_runner_journal()
        try:
            assert ledger.replace_accounts_locked({"a": {"status": "ok"}}) is True
            assert ledger.replace_accounts_locked({"a": {"status": "ok"}}) is False  # unchanged
            assert ledger_journal.runner_journal().pending() == []
            assert ledger.read_ledger()["accounts"] == {"a": {"status": "ok"}}
        finally:
            ledger_journal.reset_runner_journal()


def test_concurrent_materializes_never_share_a_temp_file(tmp_path):
    import threading
    with temp_env():
        from viberpit import paths, store_view as sv
        s = sv.StoreViewStore(tmp_path)
        s.sync(VIEW, lease_s=60)
        errors: list[BaseException] = []

        def run():
            try:
                s.materialize()
            except BaseException as exc:  # noqa: BLE001 — surfaced by the assert below
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        assert errors == []
        leftovers = [p.name for d in (paths.root(), paths.store_dir()) for p in d.iterdir()
                     if p.name.endswith(".tmp") or p.name.startswith((".accounts", ".config"))]
        assert leftovers == []
