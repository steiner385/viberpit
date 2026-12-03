"""The server half of the needs-you parity lock (Android plan 4, Task 1A).

``web/src/session/triage-parity.json`` is shared with
``web/src/session/triageTier.parity.test.ts``, which runs the same cases through the web
rule (``sessionTriage`` / ``isBackgroundSession`` / ``needsYouCount``). This test runs
them through ``server/sessions/triage.py``, the rule behind
``GET /api/sessions/attention``. A change to either copy that the other lacks turns one
of the two red.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from server.sessions import triage

_FIXTURE = Path(__file__).resolve().parents[2] / "web" / "src" / "session" / "triage-parity.json"
_DOC = json.loads(_FIXTURE.read_text())
_CASES = _DOC["cases"]


def test_fixture_has_cases():
    assert len(_CASES) > 40


@pytest.mark.parametrize("case", _CASES, ids=[c["name"] for c in _CASES])
def test_case(case):
    session = case["session"]
    assert triage.tier(session) == case["tier"]
    assert triage.is_background(session) is case["background"]
    assert triage.counts([session]).needs_you == (1 if case["needsYou"] else 0)


def test_counts_over_every_case_match_the_fixture():
    got = triage.counts([c["session"] for c in _CASES])
    assert got.to_wire() == _DOC["expectedCounts"]
