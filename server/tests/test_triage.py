"""Unit tests for ``server/sessions/triage.py`` beyond the shared parity fixture: the
counts' own shape (the only-session id, working/waiting) and wire-shape tolerance."""
from __future__ import annotations

from server.sessions import triage


def _s(sid: str, status: str, **kw) -> dict:
    return {"id": sid, "status": status, "prs": [], **kw}


def test_only_needs_you_session_id_is_set_iff_exactly_one():
    one = triage.counts([_s("a", "waiting_input"), _s("b", "in_progress")])
    assert one.needs_you == 1
    assert one.only_needs_you_session_id == "a"
    two = triage.counts([_s("a", "waiting_input"), _s("b", "handed_back")])
    assert two.needs_you == 2
    assert two.only_needs_you_session_id is None
    none = triage.counts([_s("a", "idle")])
    assert none.needs_you == 0
    assert none.only_needs_you_session_id is None


def test_snoozed_session_is_never_the_only_one():
    c = triage.counts([_s("a", "waiting_input", snooze={"at": "x", "until": None}),
                       _s("b", "waiting_question")])
    assert (c.needs_you, c.only_needs_you_session_id) == (1, "b")


def test_working_and_waiting_count_foreground_only():
    c = triage.counts([
        _s("a", "in_progress"),
        _s("b", "retrying"),
        _s("c", "in_progress", workClass="maintenance"),       # background
        _s("d", "waiting_external"),
        _s("e", "queued", workClass="maintenance"),             # background
        _s("f", "needs_attention", usageStalled=True),          # waiting
    ])
    assert (c.working, c.waiting, c.needs_you) == (2, 2, 0)


def test_empty_list():
    assert triage.counts([]).to_wire() == {
        "needsYou": 0, "working": 0, "waiting": 0, "onlyNeedsYouSessionId": None}


def test_tolerates_missing_and_null_fields():
    """The browser serializer omits `liveness` on some paths and emits `prs: []`;
    a null `prs` or a missing key must read the same as an empty one."""
    assert triage.tier({"status": "done", "prs": None}) == "your-turn"
    assert triage.tier({"status": "done"}) == "your-turn"
    assert triage.tier({"status": "waiting_input", "liveness": None}) == "needs-you"
    assert triage.tier({"status": "waiting_input", "liveness": ""}) == "needs-you"
    assert triage.tier({}) == "waiting"


def test_counts_accepts_any_iterable():
    assert triage.counts(iter([_s("a", "ready_review")])).needs_you == 1
