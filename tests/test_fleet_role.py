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
