"""``GET /api/sessions/attention`` — the needs-you summary the web Sessions badge and the
Android widget share (Android plan 4, Task 1A).

It must be computed over the SAME per-session dicts ``GET /api/sessions`` serializes, so
the counts are asserted against ``triage.counts`` over the list route's own response.
"""
from __future__ import annotations

import json
import os
from unittest.mock import patch

from fastapi.testclient import TestClient

from server.app import create_app
from server.assistant.policy import device_route_allowed
from server.github.pr_status import PullRequestInfo
from server.sessions import triage
from server.sessions.engine import AgentEngine
from server.sessions.types import SessionRecord
from server.tests.test_assistant_external_token import _mint_and_insert

_ENV = {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:", "VIBERPIT_DEV": "1",
        "VIBERPIT_TAILNET_ALLOWLIST": "", "VIBERPIT_SESSION_SECRET": "x" * 32,
        "VIBERPIT_DEVICE_TOKENS_ENABLED": "true"}
_ALICE = {"Tailscale-User-Login": "alice@example.com"}
_SECRET_TITLE = "Rotate the payroll signing key"
_SECRET_REPO = "acme/secret-repo"


def _rec(sid: str, status: str, **kw) -> SessionRecord:
    return SessionRecord(id=sid, name=f"{_SECRET_TITLE} {sid}", account="a",
                         engine=AgentEngine.CLAUDE_CODE, engine_session_id="",
                         cols=80, rows=24, cwd="/tmp", repo=_SECRET_REPO, status=status, **kw)


_RECORDS = [
    _rec("ask", "waiting_question"),
    _rec("busy", "in_progress"),
    _rec("busy-maint", "in_progress", origin="pr-doctor"),   # background: not counted
    _rec("parked", "waiting_external"),
    _rec("red", "done"),                                     # failing PR → error
    _rec("snoozed", "waiting_input",
         snooze={"at": "2026-12-01T00:00:00Z", "until": None, "reason": "later", "by": "user"}),
    _rec("restart", "idle", interrupted_by_restart=True),    # → needs-you
]


class _Sessions:
    """A facade double: the list route's reads, nothing else."""

    def __init__(self, records: list[SessionRecord]):
        self._records = records
        self.list_calls: list[dict] = []

    async def list_sessions(self, **kw):
        self.list_calls.append(kw)
        return list(self._records)

    async def prs_for_many(self, session_ids, *, timeout=None):
        return {"red": [PullRequestInfo(number=9, url="u", state="open", checks="failing",
                                        title=f"PR for {_SECRET_TITLE}")]}


def _client(records=_RECORDS, env=_ENV) -> tuple[TestClient, _Sessions]:
    with patch.dict(os.environ, env):
        app = create_app()
    fake = _Sessions(records)
    app.state.sessions = fake
    return TestClient(app), fake


def test_shape_and_counts_match_the_list_route():
    with patch.dict(os.environ, _ENV):
        c, _ = _client()
        with c:
            listed = c.get("/api/sessions", headers=_ALICE)
            got = c.get("/api/sessions/attention", headers=_ALICE)
    assert listed.status_code == 200 and got.status_code == 200, got.text
    body = got.json()
    assert set(body) == {"needsYou", "working", "waiting", "onlyNeedsYouSessionId"}
    # The same rule over the same dicts the list route serialized.
    assert body == triage.counts(listed.json()).to_wire()
    # ask + restart; snoozed and the background pr-doctor session are not counted.
    assert body == {"needsYou": 2, "working": 1, "waiting": 1, "onlyNeedsYouSessionId": None}


def test_only_session_id_when_exactly_one_needs_you():
    with patch.dict(os.environ, _ENV):
        c, _ = _client([_rec("ask", "ready_review"), _rec("busy", "in_progress")])
        with c:
            body = c.get("/api/sessions/attention", headers=_ALICE).json()
    assert body == {"needsYou": 1, "working": 1, "waiting": 0, "onlyNeedsYouSessionId": "ask"}


def test_returns_no_titles_repos_or_text():
    with patch.dict(os.environ, _ENV):
        c, _ = _client()
        with c:
            raw = c.get("/api/sessions/attention", headers=_ALICE).text
    assert _SECRET_TITLE not in raw
    assert _SECRET_REPO not in raw
    # Only counts and at most one id: every value is an int or null/str id.
    assert all(isinstance(v, int) or v is None for v in json.loads(raw).values())


def test_lists_like_the_badge_does_no_assistants_no_viewing():
    """The badge's list never asks for assistant threads; neither does the summary, and a
    `?kind=assistant` on it selects nothing different."""
    with patch.dict(os.environ, _ENV):
        c, fake = _client()
        with c:
            c.get("/api/sessions/attention?kind=assistant&viewing=1", headers=_ALICE)
    assert fake.list_calls == [{}]


def test_identity_scoping_matches_the_list_route():
    """Same dependency, same gate: an identity off the allowlist is refused by both
    routes with the same status, and an allowed one is served by both."""
    env = {**_ENV, "VIBERPIT_TAILNET_ALLOWLIST": "alice@example.com"}
    bob = {"Tailscale-User-Login": "bob@example.com"}
    with patch.dict(os.environ, env):
        c, _ = _client(env=env)
        with c:
            refused = [c.get(p, headers=bob).status_code
                       for p in ("/api/sessions", "/api/sessions/attention")]
            served = [c.get(p, headers=_ALICE).status_code
                      for p in ("/api/sessions", "/api/sessions/attention")]
    assert refused[0] in (401, 403) and refused[0] == refused[1]
    assert served == [200, 200]


def test_device_token_reaches_attention_but_not_the_session_list():
    assert device_route_allowed("GET", "/api/sessions/attention")
    assert not device_route_allowed("GET", "/api/sessions")
    assert not device_route_allowed("POST", "/api/sessions/attention")
    with patch.dict(os.environ, _ENV):
        c, _ = _client()
        with c:
            tok = _mint_and_insert(c, "alice@example.com", "device")
            bearer = {"Authorization": f"Bearer {tok}"}
            ok = c.get("/api/sessions/attention", headers=bearer)
            assert ok.status_code == 200, ok.text
            assert ok.json()["needsYou"] == 2
            refused = c.get("/api/sessions", headers=bearer)
            assert refused.status_code == 403
            assert refused.json()["error"]["code"] == "DEVICE_ROUTE_FORBIDDEN"


def test_attention_skips_the_unread_query_the_list_still_makes():
    """`unread` is a per-identity cosmetic flag no tier reads: the summary never pays for
    the read-state query, while the list keeps it."""
    calls: list[str] = []

    async def _spy(identity):
        calls.append(identity)
        return set()

    with patch.dict(os.environ, _ENV):
        c, _ = _client()
        with c, patch("server.api.sessions.read_state.unread_ids", _spy):
            assert c.get("/api/sessions/attention", headers=_ALICE).status_code == 200
            assert calls == []
            assert c.get("/api/sessions", headers=_ALICE).status_code == 200
            assert calls == ["alice@example.com"]
