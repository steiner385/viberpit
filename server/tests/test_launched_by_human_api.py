"""POST /api/sessions and fork stamp ``launched_by_human`` only for a human_sender."""
from __future__ import annotations

import os
from unittest.mock import patch

import pytest

from server.sessions.orchestrator import SessionOrchestrator
from server.tests.test_output_style import _ENV, _H, SID, _client


def _create_kwargs(human: bool) -> dict:
    seen: dict = {}

    async def fake_create(self, *a, **k):
        seen.update(k)
        raise KeyError("stop here")

    with patch.dict(os.environ, _ENV), _client() as c, \
            patch.object(SessionOrchestrator, "create_session", fake_create), \
            patch("server.api.sessions.human_sender", return_value=human):
        c.post("/api/sessions", json={"name": "x"}, headers=_H)
    return seen


def test_human_create_carries_the_marker():
    assert _create_kwargs(True)["launched_by_human"] is True


def test_non_human_create_sends_no_marker():
    assert "launched_by_human" not in _create_kwargs(False)


@pytest.mark.parametrize("human", [True, False])
def test_fork_marker_follows_human_sender(human):
    seen: dict = {}

    async def fake_fork(self, session_id, **k):
        seen.update(k)
        return {"sessionId": "c", "prefill": None}

    with patch.dict(os.environ, _ENV), _client() as c, \
            patch.object(SessionOrchestrator, "fork_session", fake_fork), \
            patch("server.api.sessions.human_sender", return_value=human):
        r = c.post(f"/api/sessions/{SID}/fork", headers=_H, json={
            "mode": "reply", "atTurnId": "t1",
            "requestId": "11111111-1111-4111-8111-111111111111"})
    assert r.status_code == 201, r.text
    assert seen.get("launched_by_human", False) is human
    assert ("launched_by_human" in seen) is human
