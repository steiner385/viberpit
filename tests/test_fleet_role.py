import os

from tests.helpers import temp_env


def test_env_worker_is_worker(monkeypatch):
    with temp_env():
        monkeypatch.setenv("VIBERPIT_DAEMON_ROLE", "worker")
        from viberpit import fleet_role
        assert fleet_role.is_worker()


def test_sentinel_makes_an_env_less_process_a_worker(monkeypatch):
    with temp_env():
        monkeypatch.delenv("VIBERPIT_DAEMON_ROLE", raising=False)
        from viberpit import fleet_role, paths
        assert not fleet_role.is_worker()
        fleet_role.write_sentinel("thready", now=1.0)
        assert fleet_role.is_worker()
        assert oct(os.stat(fleet_role.sentinel_path()).st_mode)[-3:] == "600"
        assert fleet_role.sentinel_path().parent == paths.root()


def test_sentinel_closes_manifest_and_refresh_gates(monkeypatch):
    with temp_env():
        monkeypatch.delenv("VIBERPIT_DAEMON_ROLE", raising=False)
        from viberpit import fleet_role, account_registry, accounts
        fleet_role.write_sentinel("thready")
        assert not accounts.is_refresh_authority()
        import pytest
        with pytest.raises(account_registry.ManifestNotWritable):
            with account_registry.locked_manifest():
                pass


def test_a_sentinel_naming_this_host_as_primary_is_ignored(monkeypatch, caplog):
    """Only a runner writes the sentinel; one naming this host can only have landed on the
    primary through a shared mount, and honouring it would strip the primary's authority."""
    import logging
    import socket
    with temp_env():
        monkeypatch.delenv("VIBERPIT_DAEMON_ROLE", raising=False)
        from viberpit import accounts, fleet_role
        monkeypatch.setattr(fleet_role, "_self_named_reported", False)
        fleet_role.write_sentinel(socket.gethostname())
        with caplog.at_level(logging.ERROR, logger=fleet_role.log.name):
            assert not fleet_role.is_worker()
            assert not fleet_role.is_worker()
            assert accounts.is_refresh_authority()
        assert [r.getMessage().split(";")[0] for r in caplog.records] == [
            "runner sentinel names this host as primary"]          # logged once
        # the env still wins
        monkeypatch.setenv("VIBERPIT_DAEMON_ROLE", "worker")
        assert fleet_role.is_worker()


def test_an_empty_or_garbled_sentinel_still_marks_a_worker(monkeypatch):
    with temp_env():
        monkeypatch.delenv("VIBERPIT_DAEMON_ROLE", raising=False)
        from viberpit import fleet_role, paths
        paths.ensure_root()
        for body in ("", "{garbled", "[]", '{"primary": 7}'):
            fleet_role.sentinel_path().write_text(body)
            assert fleet_role.is_worker(), body
