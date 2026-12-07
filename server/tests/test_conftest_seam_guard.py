"""The conftest ``_guard_orchestrator_seams`` fixture repairs a leaked orchestrator patch.

Two tests, in file order (``--dist loadfile`` keeps them on one worker): the first
leaks a patch on purpose, the second proves the guard restored the real function
before it ran and named the leaker in a WARNING.
"""
from __future__ import annotations

from unittest.mock import patch

from server.sessions import orchestrator, selection

_LEAKER = "test_a_leaked_select_account_patch_is_left_behind"


def test_a_leaked_select_account_patch_is_left_behind():
    # Deliberately never stopped: simulates a fixture whose teardown raised first.
    # (The patch is global state; the guard in the NEXT test's setup undoes it.)
    patch("server.sessions.orchestrator.select_account", return_value="leak").start()
    assert orchestrator.select_account is not selection.select_account


def test_the_guard_restored_the_real_select_account():
    from server.tests import conftest

    assert orchestrator.select_account is selection.select_account
    assert any(
        label == "select_account" and _LEAKER in nodeid
        for label, nodeid in conftest.SEAM_REPAIRS
    ), conftest.SEAM_REPAIRS
