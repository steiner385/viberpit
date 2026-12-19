"""resolve_target — which browser a session's `use_browser` call lands on (spec §4)."""
from __future__ import annotations

from server.browsers.probe import Browser
from server.browsers.resolve import (ASK_MESSAGE, NONE_MESSAGE, Resolution, browser_ready_prompt,
                                     candidate_json, resolve_target, switch_failed_prompt)

MINE = Browser("d-mine", "Work Mac", "darwin", 1000, "alpha")
OTHER = Browser("d-other", "Home PC", "win32", 2000, "beta")
THIRD = Browser("d-third", "Laptop", "linux", 3000, "gamma")


def _resolve(browsers, *, preferred=None, requested=None, block=None, error=None) -> Resolution:
    return resolve_target(browsers=list(browsers), preferred_device_id=preferred,
                          requested_device_id=requested, session_account="alpha",
                          switch_block=block or (lambda _a: None), error=error)


def test_preferred_online_on_session_account_selects_without_asking():
    r = _resolve([MINE, OTHER], preferred="d-mine")
    assert r.kind == "select" and r.target == MINE
    assert r.message == 'Call select_browser with deviceId "d-mine", then continue.'


def test_preferred_online_on_another_account_switches():
    r = _resolve([MINE, OTHER], preferred="d-other")
    assert r.kind == "switch" and r.target == OTHER
    assert r.message == ("Switching this session to account beta so it can reach Home PC. "
                         "End your turn now; you will be resumed with browser access.")


def test_requested_id_wins_over_preferred():
    r = _resolve([MINE, OTHER], preferred="d-mine", requested="d-other")
    assert r.kind == "switch" and r.target == OTHER


def test_requested_id_on_session_account_selects():
    r = _resolve([MINE, OTHER], preferred="d-other", requested="d-mine")
    assert r.kind == "select" and r.target == MINE


def test_requested_id_no_longer_listed_asks():
    r = _resolve([MINE, OTHER], requested="gone")
    assert r.kind == "ask" and r.target is None
    assert [b for b, _ in r.candidates] == [MINE, OTHER]


def test_preferred_offline_with_two_online_asks_listing_both():
    r = _resolve([MINE, OTHER], preferred="offline-device")
    assert r.kind == "ask" and r.target is None
    assert [b for b, _ in r.candidates] == [MINE, OTHER]
    assert r.message == ASK_MESSAGE


def test_no_preferred_asks_even_with_one_browser():
    """The preferred browser is the only one ever used without asking."""
    r = _resolve([OTHER])
    assert r.kind == "ask" and [b for b, _ in r.candidates] == [OTHER]


def test_blocked_switch_asks_with_the_reason_on_that_candidate():
    r = _resolve([MINE, OTHER], preferred="d-other",
                 block=lambda a: "pinned to another account" if a == "beta" else None)
    assert r.kind == "ask" and r.target is None
    assert dict((b.device_id, why) for b, why in r.candidates) == {
        "d-mine": None, "d-other": "pinned to another account"}


def test_every_other_account_candidate_carries_its_block_reason():
    r = _resolve([MINE, OTHER, THIRD],
                 block=lambda a: "account disabled" if a == "gamma" else None)
    assert dict((b.device_id, why) for b, why in r.candidates) == {
        "d-mine": None, "d-other": None, "d-third": "account disabled"}


def test_empty_list_is_none():
    r = _resolve([], preferred="d-mine")
    assert r.kind == "none" and r.target is None and r.candidates == ()
    assert r.message == NONE_MESSAGE


def test_probe_error_with_no_browsers_is_error_carrying_it():
    r = _resolve([], error="unsupported: claude binary not found")
    assert r.kind == "error"
    assert r.message == "Could not check for browsers: unsupported: claude binary not found"


def test_error_is_ignored_when_browsers_are_listed():
    r = _resolve([MINE], preferred="d-mine", error="boom")
    assert r.kind == "select"


def test_candidate_json_shape():
    assert candidate_json(OTHER, "account disabled") == {
        "deviceId": "d-other", "label": "Home PC", "platform": "win32", "account": "beta",
        "connectedSince": "1970-01-01T00:00:02+00:00", "unavailable": "account disabled"}
    assert "unavailable" not in candidate_json(MINE, None)


def test_label_falls_back_to_device_id():
    nameless = Browser("d-x", "", "linux", 0, "beta")
    assert "reach d-x." in _resolve([nameless], requested="d-x").message


def test_prompts_after_a_switch():
    assert browser_ready_prompt("beta") == (
        "<browser-ready>You are now on account beta. Call use_browser again to select the "
        "browser, then continue the task.</browser-ready>")
    assert switch_failed_prompt("beta", "failed") == (
        "<browser-ready>The switch to account beta did not happen (failed). Call use_browser "
        "again and ask the user which browser to use.</browser-ready>")
