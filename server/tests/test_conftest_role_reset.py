"""conftest's _reset_runner_role clears a leaked worker role and sentinel between tests.

The two tests run in file order (and land on the same xdist worker under
``--dist loadfile``): the first leaks a role, a sentinel in the shared root and the runner
singletons WITHOUT monkeypatch, the second asserts none of it survived.
"""
import os

from viberpit import credential_envelope, fleet_role, ledger_journal, store_view
from viberpit.env_compat import LEGACY_PREFIX

_LEGACY_ROLE_ENV = LEGACY_PREFIX + "DAEMON_ROLE"

_leaked: list[str] = []


def test_a_leaks_a_worker_role_and_sentinel():
    os.environ[fleet_role.ROLE_ENV] = "worker"
    os.environ[_LEGACY_ROLE_ENV] = "worker"
    fleet_role.write_sentinel("primary-host")
    store_view.runner_store_view()
    ledger_journal.runner_journal()
    credential_envelope.runner_store()
    assert fleet_role.is_worker()
    _leaked.append(str(fleet_role.sentinel_path()))


def test_b_the_next_test_sees_none_of_it():
    assert _leaked, "test_a must run first in this file"
    assert fleet_role.ROLE_ENV not in os.environ
    assert _LEGACY_ROLE_ENV not in os.environ
    assert not os.path.exists(_leaked[0])
    assert not fleet_role.is_worker()
    assert store_view._STORE is None
    assert ledger_journal._JOURNAL is None
    assert credential_envelope._STORE is None and credential_envelope._RC_STORE is None
