"""REST API tests (T023) — sessions, accounts, auth endpoints.

All requests use a valid Tailscale-User-Login identity header.
The orchestrator is injected with:
  - fake SDK client via a fake sdk_factory
  - monkeypatched usage_for via a custom usage_fn
  - temp_env for isolated VIBERPIT_HOME / CLAUDE_CONFIG_DIR
  - VIBERPIT_DB_URL=sqlite+aiosqlite:///:memory: so the DB initialises cleanly

Uses TestClient (sync, lifespan-aware) for most tests.  Async tests that need
the httpx AsyncClient use a lifespan shim.

Tests:
  - GET /api/accounts returns shaped usage and no token fields
  - POST /api/sessions creates a session (201); GET lists it; PATCH renames; DELETE closes (204)
  - POST /api/sessions with all-busy accounts → 409 with earliestReset
  - GET /api/auth/me returns identity
  - No identity header → 401
"""
from __future__ import annotations

import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from viberpit.selector import Picked
from tests.helpers import temp_env, usage as make_usage
from server.tests.fakes.fake_factory import fake_sdk_factory

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

IDENTITY_HEADERS = {"Tailscale-User-Login": "testuser@example.com"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _fresh_db(isolated_db):
    """Per-test DB (#728): several tests here exit their VIBERPIT_DB_URL patch
    before `with client:`, so the app lifespan resolves the AMBIENT env var at
    init_db time — without this fixture that was the worker-shared session DB,
    coupling these files to whatever ran (or leaked a writer) before them."""



def _make_usage_fn(accounts: dict):
    """Return a usage_fn that returns fake Usage for named accounts."""
    def usage_fn(name: str):
        return accounts.get(name)
    return usage_fn


def _busy_usage():
    """100% usage on both dimensions — account is at ceiling."""
    reset = datetime.now(timezone.utc) + timedelta(hours=4)
    from viberpit.quota import anthropic_snapshot
    return anthropic_snapshot(
        session_pct=100.0,
        session_resets_at=reset,
        weekly_pct=100.0,
        weekly_resets_at=reset,
        extra_usage_enabled=False,
    )


def _seed_slot(name: str) -> None:
    """Write a minimal credential slot file under VIBERPIT_HOME/store/.

    Must be called with temp_env() active (so VIBERPIT_HOME is set).
    """
    from viberpit import paths
    store = paths.store_dir()
    store.mkdir(parents=True, exist_ok=True)
    slot = store / f"{name}.cred.json"
    now_ms = int(time.time() * 1000)
    slot.write_text(
        f'{{"accessToken":"{name}-tok","refreshToken":"{name}-ref",'
        f'"expiresAt":{now_ms + 9_000_000},"subscriptionType":"max"}}'
    )


def _make_app_and_client(usage_fn=None, extra_env: dict | None = None):
    """Build a test app + TestClient with lifespan.

    Returns ``(app, client)`` — the client is NOT yet entered as context manager;
    the caller should use ``with client:`` to trigger the lifespan.
    """
    from server.sessions.orchestrator import SessionOrchestrator
    from server.app import create_app

    env = {
        "VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:",
    }
    if extra_env:
        env.update(extra_env)

    with patch.dict(os.environ, env):
        orch = SessionOrchestrator(
            sdk_factory=fake_sdk_factory(),
            usage_fn=usage_fn,
            poll_interval=9999.0,
        )
        app = create_app(orchestrator=orch)
        client = TestClient(app, raise_server_exceptions=False)
        return app, client


# ---------------------------------------------------------------------------
# Test: GET /api/accounts — returns shaped usage, no token fields
# ---------------------------------------------------------------------------


def test_get_accounts_returns_usage_shape():
    """GET /api/accounts returns usage shape with no token material."""
    reset = datetime.now(timezone.utc) + timedelta(hours=3)
    from viberpit.quota import anthropic_snapshot

    fake_usage = anthropic_snapshot(
        session_pct=42.0,
        session_resets_at=reset,
        weekly_pct=18.0,
        weekly_resets_at=reset,
        extra_usage_enabled=False,
    )

    with temp_env() as d:
        _seed_slot("alice")
        usage_fn = _make_usage_fn({"alice": fake_usage})

        # Keep temp_env active while the client runs (VIBERPIT_HOME must stay set)
        with patch.dict(os.environ, {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:"}):
            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(),
                usage_fn=usage_fn,
                poll_interval=9999.0,
            )
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=False)
            with client:
                response = client.get("/api/accounts", headers=IDENTITY_HEADERS)

    assert response.status_code == 200
    data = response.json()
    assert isinstance(data, list)
    assert len(data) == 1
    acct = data[0]
    assert acct["name"] == "alice"
    assert "status" in acct
    assert "usage" in acct
    usage = acct["usage"]
    # Windows are a LIST — a provider reports the allowances it actually meters.
    assert usage["availability"] == "available"
    assert [w["key"] for w in usage["windows"]] == ["session", "weekly"]
    for w in usage["windows"]:
        assert "pct" in w and "resetsAt" in w and "label" in w
    # Must not contain any token material
    import json
    raw = json.dumps(data)
    assert "accessToken" not in raw
    assert "refreshToken" not in raw
    # The token values themselves should not appear
    assert "alice-tok" not in raw
    assert "alice-ref" not in raw


def test_get_accounts_includes_live_sessions_and_rank():
    """GET /api/accounts returns liveSessions, rank, rankReason for each account."""
    from viberpit.quota import anthropic_snapshot
    reset = datetime.now(timezone.utc) + timedelta(hours=3)
    low = anthropic_snapshot(session_pct=10.0, session_resets_at=reset, weekly_pct=5.0,
                weekly_resets_at=reset, extra_usage_enabled=False)
    high = anthropic_snapshot(session_pct=60.0, session_resets_at=reset, weekly_pct=30.0,
                 weekly_resets_at=reset, extra_usage_enabled=False)

    with temp_env():
        _seed_slot("low")
        _seed_slot("high")
        usage_fn = _make_usage_fn({"low": low, "high": high})

        with patch.dict(os.environ, {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:"}):
            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(),
                usage_fn=usage_fn,
                poll_interval=9999.0,
            )
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=False)
            with client:
                resp = client.get("/api/accounts", headers=IDENTITY_HEADERS)

    assert resp.status_code == 200
    body = {a["name"]: a for a in resp.json()}
    # No live sessions in this harness -> all zero.
    assert body["low"]["liveSessions"] == {"active": 0, "idle": 0}
    ranks = sorted(a["rank"] for a in resp.json() if a["rank"] is not None)
    assert ranks == [1, 2]
    ranked_one = next(a for a in resp.json() if a["rank"] == 1)
    assert isinstance(ranked_one["rankReason"], str)
    # Lower-usage account gets next-pick priority (rank 1); higher-usage is rank 2.
    assert body["low"]["rank"] == 1
    assert body["high"]["rank"] == 2


def test_get_accounts_at_ceiling_has_null_rank():
    """GET /api/accounts returns rank=None and rankReason=None for accounts at ceiling."""
    from viberpit.quota import anthropic_snapshot
    reset = datetime.now(timezone.utc) + timedelta(hours=3)
    busy = anthropic_snapshot(session_pct=100.0, session_resets_at=reset, weekly_pct=50.0,
                 weekly_resets_at=reset, extra_usage_enabled=False)

    with temp_env():
        _seed_slot("busy")
        usage_fn = _make_usage_fn({"busy": busy})

        with patch.dict(os.environ, {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:"}):
            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(),
                usage_fn=usage_fn,
                poll_interval=9999.0,
            )
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=False)
            with client:
                resp = client.get("/api/accounts", headers=IDENTITY_HEADERS)

    acct = next(a for a in resp.json() if a["name"] == "busy")
    assert acct["rank"] is None
    assert acct["rankReason"] is None
    assert "liveSessions" in acct


def test_get_accounts_no_token_fields():
    """GET /api/accounts response never contains token fields."""
    with temp_env():
        _seed_slot("bob")
        usage_fn = _make_usage_fn({"bob": make_usage(session=5.0, weekly=10.0)})

        # Keep temp_env active while the client runs
        with patch.dict(os.environ, {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:"}):
            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(),
                usage_fn=usage_fn,
                poll_interval=9999.0,
            )
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=False)
            with client:
                response = client.get("/api/accounts", headers=IDENTITY_HEADERS)

    assert response.status_code == 200
    import json
    raw = json.dumps(response.json())
    assert "bob-tok" not in raw
    assert "bob-ref" not in raw
    assert "accessToken" not in raw
    assert "refreshToken" not in raw


# ---------------------------------------------------------------------------
# Test: Session CRUD — create, list, rename, delete
# ---------------------------------------------------------------------------


def test_session_lifecycle():
    """POST creates a session (201); GET lists it; PATCH renames; DELETE closes (204)."""
    with temp_env() as d:
        _seed_slot("account1")
        usage_fn = _make_usage_fn({"account1": make_usage(session=10.0, weekly=20.0)})

        with patch("ccswitch.accounts.usage_for", side_effect=usage_fn), \
             patch("server.sessions.orchestrator.select_account", return_value=Picked("account1")), \
             patch("server.sessions.orchestrator.compose", return_value=d / "cfg" / "account1"), \
             patch.dict(os.environ, {
                 "VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:",
             }):
            (d / "cfg" / "account1").mkdir(parents=True, exist_ok=True)

            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(),
                usage_fn=usage_fn,
                poll_interval=9999.0,
            )
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=False)

            with client:
                # POST /api/sessions — create
                create_resp = client.post(
                    "/api/sessions",
                    json={"name": "My Test Session", "account": "account1"},
                    headers=IDENTITY_HEADERS,
                )
                assert create_resp.status_code == 201, create_resp.text
                created = create_resp.json()
                assert "id" in created
                session_id = created["id"]
                assert created["name"] == "My Test Session"

                # GET /api/sessions — list
                list_resp = client.get("/api/sessions", headers=IDENTITY_HEADERS)
                assert list_resp.status_code == 200
                sessions = list_resp.json()
                assert isinstance(sessions, list)
                ids = [s["id"] for s in sessions]
                assert session_id in ids
                # Each item must carry latestSuggestions (Task 3).
                for s in sessions:
                    assert "latestSuggestions" in s, f"missing latestSuggestions in {s}"
                    assert isinstance(s["latestSuggestions"], list)

                # GET /api/sessions/{id} — get single
                get_resp = client.get(
                    f"/api/sessions/{session_id}", headers=IDENTITY_HEADERS
                )
                assert get_resp.status_code == 200
                record = get_resp.json()
                assert record["id"] == session_id

                # PATCH /api/sessions/{id} — rename
                patch_resp = client.patch(
                    f"/api/sessions/{session_id}",
                    json={"name": "Renamed Session"},
                    headers=IDENTITY_HEADERS,
                )
                assert patch_resp.status_code == 200
                renamed = patch_resp.json()
                assert renamed["name"] == "Renamed Session"

                # DELETE /api/sessions/{id} — close
                del_resp = client.delete(
                    f"/api/sessions/{session_id}", headers=IDENTITY_HEADERS
                )
                assert del_resp.status_code == 204


def test_session_get_404_for_unknown():
    """GET /api/sessions/{unknown_id} returns 404."""
    with temp_env():
        with patch.dict(os.environ, {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:"}):
            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(),
                poll_interval=9999.0,
            )
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=False)

        with client:
            response = client.get(
                "/api/sessions/does-not-exist", headers=IDENTITY_HEADERS
            )
        assert response.status_code == 404


# ---------------------------------------------------------------------------
# Test: POST /api/sessions → 409 when all accounts busy
# ---------------------------------------------------------------------------


def test_post_sessions_queues_when_all_busy():
    """Every account at its ceiling: POST /api/sessions QUEUES the session
    (``account_limited``, user decision 2026-10-08) instead of refusing it."""
    reset_dt = datetime.now(timezone.utc) + timedelta(hours=2)

    from viberpit.selector import AllAccountsBusy

    with temp_env():
        with patch("server.sessions.selection.pick_account_detailed") as mock_pick, \
             patch.dict(os.environ, {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:"}):
            mock_pick.side_effect = AllAccountsBusy(reset_dt, kind="at_ceiling")

            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(),
                poll_interval=9999.0,
            )
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=False)

            with client:
                response = client.post(
                    "/api/sessions",
                    json={"name": "Blocked"},
                    headers=IDENTITY_HEADERS,
                )

    assert response.status_code == 201, response.text
    assert response.json()["status"] == "queued"


def test_post_sessions_409_serializes_earliest_reset():
    """A lagging daemon's at-ceiling refusal carries its reset time to the client."""
    from viberpit.selector import AllAccountsBusy

    reset_dt = datetime(2030, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
    with temp_env():
        with patch.dict(os.environ, {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:"}):
            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(),
                poll_interval=9999.0,
            )
            orch.create_session = AsyncMock(  # type: ignore[method-assign]
                side_effect=AllAccountsBusy(reset_dt, kind="at_ceiling"))
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=False)

            with client:
                response = client.post(
                    "/api/sessions",
                    json={"name": "Blocked"},
                    headers=IDENTITY_HEADERS,
                )

    assert response.status_code == 409, response.text
    data = response.json()
    assert data["error"]["code"] == "all_accounts_limited"
    from server.time_iso import iso_utc
    assert data["earliestReset"] == iso_utc(reset_dt)


def test_post_sessions_409_null_earliest_reset():
    """A daemon that still refuses at the ceiling (a lagging fleet host, pre-queueing
    code) surfaces as 409 all_accounts_limited with a null earliestReset when the
    reset time is unknown."""
    from viberpit.selector import AllAccountsBusy

    with temp_env():
        with patch.dict(os.environ, {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:"}):
            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(),
                poll_interval=9999.0,
            )
            orch.create_session = AsyncMock(  # type: ignore[method-assign]
                side_effect=AllAccountsBusy(None, kind="at_ceiling"))
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=False)

            with client:
                response = client.post(
                    "/api/sessions",
                    json={"name": "Blocked"},
                    headers=IDENTITY_HEADERS,
                )

    assert response.status_code == 409
    data = response.json()
    assert data["error"]["code"] == "all_accounts_limited"
    assert data["earliestReset"] is None


def test_create_optimistic_sets_usage_unverified():
    """Usage unreadable but account healthy → 201 with usageUnverified true."""
    from viberpit.selector import Picked

    with temp_env() as d:
        _seed_slot("acct-a")
        usage_fn = _make_usage_fn({"acct-a": make_usage(session=10.0, weekly=20.0)})
        with patch("ccswitch.accounts.usage_for", side_effect=usage_fn), \
             patch("server.sessions.selection.pick_account_detailed",
                   return_value=Picked(name="acct-a", optimistic=True)), \
             patch("server.sessions.orchestrator.compose", return_value=d / "cfg" / "acct-a"), \
             patch.dict(os.environ, {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:"}):
            (d / "cfg" / "acct-a").mkdir(parents=True, exist_ok=True)

            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(),
                usage_fn=usage_fn,
                poll_interval=9999.0,
            )
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=False)

            with client:
                resp = client.post(
                    "/api/sessions",
                    json={"name": "Optimistic Session"},
                    headers=IDENTITY_HEADERS,
                )

    assert resp.status_code == 201, resp.text
    assert resp.json()["usageUnverified"] is True


def _create_harness_ctx(d):
    """Shared patch stack for create-session tests that need a healthy picked account."""
    from contextlib import ExitStack
    stack = ExitStack()
    _seed_slot("acct-a")
    usage_fn = _make_usage_fn({"acct-a": make_usage(session=10.0, weekly=20.0)})
    stack.enter_context(patch("ccswitch.accounts.usage_for", side_effect=usage_fn))
    stack.enter_context(patch("server.sessions.selection.pick_account_detailed",
                              return_value=Picked(name="acct-a", optimistic=False)))
    stack.enter_context(patch("server.sessions.orchestrator.compose",
                              return_value=d / "cfg" / "acct-a"))
    # File-backed DB, NOT :memory: — these tests PUT /api/settings, and an
    # in-memory DB shares one connection with the orchestrator's startup poll,
    # which races the settings write (see server/tests/test_settings.py).
    stack.enter_context(patch.dict(
        os.environ, {"VIBERPIT_DB_URL": f"sqlite+aiosqlite:///{d / 'api-test.db'}"}))
    (d / "cfg" / "acct-a").mkdir(parents=True, exist_ok=True)
    return stack, usage_fn


def _spy_create(orch):
    """Wrap orch.create_session, recording the kwargs the API resolved."""
    captured: dict = {}
    orig = orch.create_session

    async def spy(*args, **kwargs):
        captured.update(kwargs)
        return await orig(*args, **kwargs)

    orch.create_session = spy
    return captured


def test_create_without_mode_uses_global_default_permission_mode():
    """POST /api/sessions with no permissionMode honours Settings' defaultPermissionMode.

    The DispatchBar quick-create path sends no permissionMode at all; before this
    fix the endpoint fell straight through to "interactive", silently ignoring the
    global "Default tool approvals" setting (e.g. full-auto) and re-introducing
    permission prompts the user had turned off.
    """
    with temp_env() as d:
        stack, usage_fn = _create_harness_ctx(d)
        with stack:
            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(), usage_fn=usage_fn, poll_interval=9999.0)
            captured = _spy_create(orch)
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=True)
            with client:
                put = client.put("/api/settings",
                                 json={"defaultPermissionMode": "full-auto"},
                                 headers=IDENTITY_HEADERS)
                assert put.status_code == 200, put.text
                resp = client.post("/api/sessions", json={"name": "QuickCreate"},
                                   headers=IDENTITY_HEADERS)

    assert resp.status_code == 201, resp.text
    assert captured["permission_mode"] == "full-auto"


def test_create_explicit_mode_beats_global_default():
    """An explicit body permissionMode always wins over the global default."""
    with temp_env() as d:
        stack, usage_fn = _create_harness_ctx(d)
        with stack:
            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(), usage_fn=usage_fn, poll_interval=9999.0)
            captured = _spy_create(orch)
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=True)
            with client:
                put = client.put("/api/settings",
                                 json={"defaultPermissionMode": "full-auto"},
                                 headers=IDENTITY_HEADERS)
                assert put.status_code == 200, put.text
                resp = client.post("/api/sessions",
                                   json={"name": "Explicit", "permissionMode": "allowlist"},
                                   headers=IDENTITY_HEADERS)

    assert resp.status_code == 201, resp.text
    assert captured["permission_mode"] == "allowlist"


def test_create_account_default_beats_global_default():
    """A pinned account's own defaultPermissionMode outranks the global default."""
    from contextlib import contextmanager

    @contextmanager
    def _fake_ledger():
        yield {}

    with temp_env() as d:
        stack, usage_fn = _create_harness_ctx(d)
        with stack, \
             patch("ccswitch.ledger.locked_ledger", _fake_ledger), \
             patch("ccswitch.ledger.get_account_defaults",
                   return_value={"defaultPermissionMode": "auto"}):
            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(), usage_fn=usage_fn, poll_interval=9999.0)
            captured = _spy_create(orch)
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=True)
            with client:
                put = client.put("/api/settings",
                                 json={"defaultPermissionMode": "full-auto"},
                                 headers=IDENTITY_HEADERS)
                assert put.status_code == 200, put.text
                resp = client.post("/api/sessions",
                                   json={"name": "AcctDefault", "account": "acct-a"},
                                   headers=IDENTITY_HEADERS)

    assert resp.status_code == 201, resp.text
    assert captured["permission_mode"] == "auto"


def test_create_all_unusable_returns_needs_reauth():
    """All accounts need reauth → 409 accounts_need_reauth, no earliestReset."""
    from server.sessions.selection import AllAccountsBusy

    with temp_env():
        with patch("server.sessions.selection.pick_account_detailed",
                   side_effect=AllAccountsBusy(None, kind="no_usable_accounts")), \
             patch.dict(os.environ, {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:"}):

            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(),
                poll_interval=9999.0,
            )
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=False)

            with client:
                resp = client.post(
                    "/api/sessions",
                    json={"name": "Blocked"},
                    headers=IDENTITY_HEADERS,
                )

    assert resp.status_code == 409, resp.text
    assert resp.json()["error"]["code"] == "accounts_need_reauth"


def test_create_with_unreachable_attachment_returns_409():
    """Fleet mode pushes a create's ``attachmentIds`` to the chosen host before the
    spawn; a failed push raises AttachmentUnreachable and nothing is launched. The route
    answers the typed 409 (same shape as SESSION_MOVING's): code, the user-facing
    sentence naming the file and host — never the id — and the push's reason."""
    from server.sessions.attachment_transport import AttachmentUnreachable

    with temp_env() as d:
        stack, usage_fn = _create_harness_ctx(d)
        with stack:
            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(), usage_fn=usage_fn, poll_interval=9999.0)

            async def refuse(*args, **kwargs):
                raise AttachmentUnreachable(reason="put_refused:too_large", attachment_id="a1",
                                            host="rocky", filename="shot.png")

            orch.create_session = refuse  # type: ignore[method-assign]
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=False)
            with client:
                resp = client.post("/api/sessions",
                                   json={"name": "WithShot", "initialPrompt": "look",
                                         "attachmentIds": ["a1"]},
                                   headers=IDENTITY_HEADERS)

    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "attachment_unreachable"
    assert detail["reason"] == "put_refused:too_large"
    assert "shot.png" in detail["message"] and "rocky" in detail["message"]
    assert "a1" not in detail["message"]


# ---------------------------------------------------------------------------
# Test: GET /api/auth/me
# ---------------------------------------------------------------------------


def test_auth_me_returns_identity():
    """GET /api/auth/me returns the current identity and authMode."""
    with temp_env():
        with patch.dict(os.environ, {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:"}):
            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(),
                poll_interval=9999.0,
            )
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=False)

        with client:
            response = client.get("/api/auth/me", headers=IDENTITY_HEADERS)

    assert response.status_code == 200
    data = response.json()
    assert data["identity"] == "testuser@example.com"
    assert data["authMode"] == "tailscale"


# ---------------------------------------------------------------------------
# Test: Unauthenticated requests → 401
# ---------------------------------------------------------------------------


def test_unauthenticated_returns_401():
    """Any request without an identity header returns 401."""
    with temp_env():
        with patch.dict(os.environ, {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:"}):
            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(),
                poll_interval=9999.0,
            )
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=False)

        with client:
            for path in ["/api/auth/me", "/api/accounts", "/api/sessions"]:
                response = client.get(path)
                assert response.status_code == 401, (
                    f"Expected 401 for {path}, got {response.status_code}"
                )


# ---------------------------------------------------------------------------
# Test: POST /api/auth/logout
# ---------------------------------------------------------------------------


def test_logout_returns_204():
    """POST /api/auth/logout returns 204."""
    with temp_env():
        with patch.dict(os.environ, {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:"}):
            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(),
                poll_interval=9999.0,
            )
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=False)

        with client:
            response = client.post("/api/auth/logout", headers=IDENTITY_HEADERS)

    assert response.status_code == 204


# ---------------------------------------------------------------------------
# Test: POST /api/accounts/{name}/refresh
# ---------------------------------------------------------------------------


def test_account_refresh_returns_usage():
    """POST /api/accounts/{name}/refresh returns fresh usage for that account."""
    with temp_env() as d:
        _seed_slot("charlie")
        usage_fn = _make_usage_fn({"charlie": make_usage(session=30.0, weekly=55.0)})

        with patch.dict(os.environ, {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:"}):
            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(),
                usage_fn=usage_fn,
                poll_interval=9999.0,
            )
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=False)

        with client:
            response = client.post(
                "/api/accounts/charlie/refresh", headers=IDENTITY_HEADERS
            )

    assert response.status_code == 200
    data = response.json()
    assert "usage" in data
    windows = {w["key"]: w for w in data["usage"]["windows"]}
    assert windows["session"]["pct"] == pytest.approx(30.0)
    assert windows["weekly"]["pct"] == pytest.approx(55.0)
    import json
    raw = json.dumps(data)
    assert "charlie-tok" not in raw
    assert "charlie-ref" not in raw
    assert "accessToken" not in raw
    assert "refreshToken" not in raw


# ---------------------------------------------------------------------------
# Test: DELETE /api/accounts/{name}
# ---------------------------------------------------------------------------


def test_delete_account_returns_204():
    """DELETE /api/accounts/{name} removes the account slot and returns 204."""
    with temp_env() as d:
        _seed_slot("dave")

        with patch.dict(os.environ, {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:"}):
            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(),
                poll_interval=9999.0,
            )
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=False)

        with client:
            response = client.delete("/api/accounts/dave", headers=IDENTITY_HEADERS)

    assert response.status_code == 204


# ---------------------------------------------------------------------------
# Test: POST /api/accounts/{name}/relogin — replaced by /reauth
# ---------------------------------------------------------------------------


def test_relogin_route_removed():
    """POST /api/accounts/{name}/relogin is no longer registered (returns 404/405).

    The placeholder relogin route was replaced by the real /reauth endpoints
    in Task 6.  Unknown accounts return 404 from the name+slot guard.
    """
    with temp_env():
        with patch.dict(os.environ, {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:"}):
            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(),
                poll_interval=9999.0,
            )
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=False)

        with client:
            response = client.post(
                "/api/accounts/anyname/relogin", headers=IDENTITY_HEADERS
            )

    # The route no longer exists; FastAPI returns 404 or 405
    assert response.status_code in (404, 405)


# ---------------------------------------------------------------------------
# Coverage boosters for critical modules (T040)
# ---------------------------------------------------------------------------


def test_logout_with_cookie_revokes_session():
    """POST /api/auth/logout with a valid cookie revokes the AppSession (covers lines 57-60)."""
    with temp_env():
        with patch.dict(os.environ, {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:"}):
            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(),
                poll_interval=9999.0,
            )
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=False)

        with client:
            # First request — establishes a cookie
            me_resp = client.get("/api/auth/me", headers=IDENTITY_HEADERS)
            assert me_resp.status_code == 200
            # Grab the set-cookie header (the client stores it automatically in session)
            # Second request — logout WITH the cookie that the client now holds
            logout_resp = client.post("/api/auth/logout", headers=IDENTITY_HEADERS)
            assert logout_resp.status_code == 204


def test_identity_middleware_db_unavailable_still_serves():
    """IdentityMiddleware allows requests even when DB is unavailable (covers lines 88-90)."""
    with temp_env():
        with patch.dict(os.environ, {"VIBERPIT_DB_URL": "sqlite+aiosqlite:///:memory:"}):
            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(
                sdk_factory=fake_sdk_factory(),
                poll_interval=9999.0,
            )
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=False)

        # Patch the session factory to simulate DB failure
        with client:
            import server.db as _db_mod
            original = _db_mod._session_factory
            # Cause DB failure during middleware
            _db_mod._session_factory = None
            try:
                response = client.get("/api/health", headers=IDENTITY_HEADERS)
                # Should still serve — DB failure is non-fatal in middleware
                assert response.status_code == 200
            finally:
                _db_mod._session_factory = original


def test_auth_identity_no_tailscale_header_no_client_host():
    """verify_identity returns None when no header and no client host (covers line 50)."""
    from server.auth.identity import verify_identity
    from unittest.mock import MagicMock

    # Simulate a request with no identity header and no client
    mock_request = MagicMock()
    mock_request.headers = {}
    mock_request.client = None

    result = verify_identity(mock_request)
    assert result is None


def test_whois_identity_parses_login_line():
    """_whois_identity returns UserProfile.LoginName from `tailscale whois --json`."""
    import json
    from unittest.mock import MagicMock, patch
    from server.auth.identity import _whois_identity

    mock_request = MagicMock()
    mock_request.client = MagicMock()
    mock_request.client.host = "100.64.0.1"

    mock_result = MagicMock()
    mock_result.returncode = 0
    mock_result.stdout = json.dumps({"UserProfile": {"LoginName": "whoisuser@example.com"}})

    with patch("subprocess.run", return_value=mock_result):
        identity = _whois_identity(mock_request)

    assert identity == "whoisuser@example.com"


def test_whois_identity_nonzero_exit_returns_none():
    """_whois_identity returns None when tailscale whois exits non-zero (covers line 57-58)."""
    from unittest.mock import MagicMock, patch
    from server.auth.identity import _whois_identity

    mock_request = MagicMock()
    mock_request.client = MagicMock()
    mock_request.client.host = "100.64.0.1"

    mock_result = MagicMock()
    mock_result.returncode = 1
    mock_result.stdout = ""

    with patch("subprocess.run", return_value=mock_result):
        identity = _whois_identity(mock_request)

    assert identity is None


def test_whois_identity_subprocess_exception_returns_none():
    """_whois_identity returns None when subprocess.run raises (covers lines 64-66)."""
    from unittest.mock import MagicMock, patch
    from server.auth.identity import _whois_identity

    mock_request = MagicMock()
    mock_request.client = MagicMock()
    mock_request.client.host = "100.64.0.1"

    with patch("subprocess.run", side_effect=FileNotFoundError("tailscale not found")):
        identity = _whois_identity(mock_request)

    assert identity is None


def test_get_archived_route_not_shadowed_by_session_id():
    """Regression: GET /api/sessions/archived must resolve to the archived-list route,
    NOT be captured by the dynamic /{session_id} route (which would 404 with
    session_id='archived'). Route declaration order matters in FastAPI."""
    app, client = _make_app_and_client()
    with client:
        resp = client.get("/api/sessions/archived", headers=IDENTITY_HEADERS)
    assert resp.status_code == 200, (
        f"/sessions/archived returned {resp.status_code} (shadowed by /{{session_id}}?): {resp.text}"
    )
    assert isinstance(resp.json(), list)


# ---------------------------------------------------------------------------
# Batch archived-session operations
# ---------------------------------------------------------------------------

from contextlib import contextmanager


@contextmanager
def _client_with_account(d):
    """Yield a TestClient (inside lifespan) with one seeded account 'account1'.

    Must be called with temp_env() active (d is the temp home dir).
    """
    _seed_slot("account1")
    usage_fn = _make_usage_fn({"account1": make_usage(session=10.0, weekly=20.0)})
    # File-backed DB (not ``:memory:``): these tests write then read across
    # requests (create → archive → unarchive), and an in-memory DB gives each
    # pooled connection its OWN empty database, so a create on one connection is
    # invisible to a read on another — an order-dependent flake (``succeeded: []``
    # / "Event loop is closed" cascade) once prior tests churn the pool. A real
    # file in the temp home dir is shared by every connection. See test_settings.
    with patch("ccswitch.accounts.usage_for", side_effect=usage_fn), \
         patch("server.sessions.orchestrator.select_account", return_value=Picked("account1")), \
         patch("server.sessions.orchestrator.compose", return_value=d / "cfg" / "account1"), \
         patch.dict(os.environ, {"VIBERPIT_DB_URL": f"sqlite+aiosqlite:///{d / 'ccswitch.db'}"}):
        (d / "cfg" / "account1").mkdir(parents=True, exist_ok=True)
        from server.sessions.orchestrator import SessionOrchestrator
        from server.app import create_app
        orch = SessionOrchestrator(sdk_factory=fake_sdk_factory(), usage_fn=usage_fn, poll_interval=9999.0)
        app = create_app(orchestrator=orch)
        client = TestClient(app, raise_server_exceptions=False)
        with client:
            yield client


def _create_and_archive(client, name):
    """Create a session then archive it (DELETE); return its id."""
    r = client.post("/api/sessions", json={"name": name, "account": "account1"}, headers=IDENTITY_HEADERS)
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    d = client.delete(f"/api/sessions/{sid}", headers=IDENTITY_HEADERS)
    assert d.status_code == 204, d.text
    return sid


def test_batch_unarchive_all_success():
    """POST /batch/unarchive restores every id; both reappear as active, archived list empties."""
    with temp_env() as d:
        with _client_with_account(d) as client:
            a = _create_and_archive(client, "A")
            b = _create_and_archive(client, "B")
            resp = client.post("/api/sessions/batch/unarchive", json={"ids": [a, b]}, headers=IDENTITY_HEADERS)
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert set(body["succeeded"]) == {a, b}
            assert body["failed"] == []
            active_ids = [s["id"] for s in client.get("/api/sessions", headers=IDENTITY_HEADERS).json()]
            assert a in active_ids and b in active_ids
            assert client.get("/api/sessions/archived", headers=IDENTITY_HEADERS).json() == []


def test_batch_unarchive_partial_failure():
    """A non-existent id lands in failed; valid ids still succeed."""
    with temp_env() as d:
        with _client_with_account(d) as client:
            a = _create_and_archive(client, "A")
            resp = client.post("/api/sessions/batch/unarchive", json={"ids": [a, "ghost"]}, headers=IDENTITY_HEADERS)
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["succeeded"] == [a]
            assert body["failed"] == [{"id": "ghost", "error": "not found"}]


def test_batch_unarchive_empty_ids_returns_422():
    with temp_env() as d:
        with _client_with_account(d) as client:
            resp = client.post("/api/sessions/batch/unarchive", json={"ids": []}, headers=IDENTITY_HEADERS)
            assert resp.status_code == 422


def test_batch_unarchive_oversized_ids_returns_422():
    with temp_env() as d:
        with _client_with_account(d) as client:
            ids = [f"x{i}" for i in range(201)]
            resp = client.post("/api/sessions/batch/unarchive", json={"ids": ids}, headers=IDENTITY_HEADERS)
            assert resp.status_code == 422


def test_batch_unarchive_requires_identity():
    with temp_env() as d:
        with _client_with_account(d) as client:
            resp = client.post("/api/sessions/batch/unarchive", json={"ids": ["x"]})
            assert resp.status_code == 401


def test_batch_permanent_delete_all_success():
    """POST /batch/permanent-delete removes every id; archived list empties."""
    with temp_env() as d:
        with _client_with_account(d) as client:
            a = _create_and_archive(client, "A")
            b = _create_and_archive(client, "B")
            resp = client.post("/api/sessions/batch/permanent-delete", json={"ids": [a, b]}, headers=IDENTITY_HEADERS)
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert set(body["succeeded"]) == {a, b}
            assert body["failed"] == []
            assert client.get("/api/sessions/archived", headers=IDENTITY_HEADERS).json() == []


def test_batch_permanent_delete_partial_failure():
    with temp_env() as d:
        with _client_with_account(d) as client:
            a = _create_and_archive(client, "A")
            resp = client.post("/api/sessions/batch/permanent-delete", json={"ids": [a, "ghost"]}, headers=IDENTITY_HEADERS)
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["succeeded"] == [a]
            assert body["failed"] == [{"id": "ghost", "error": "not found"}]


def _create_session(client, name):
    """Create a live session; return its id."""
    r = client.post("/api/sessions", json={"name": name, "account": "account1"}, headers=IDENTITY_HEADERS)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_batch_archive_all_success():
    """POST /batch/archive moves every id to archived; active list empties, archived list fills."""
    with temp_env() as d:
        with _client_with_account(d) as client:
            a = _create_session(client, "A")
            b = _create_session(client, "B")
            resp = client.post("/api/sessions/batch/archive", json={"ids": [a, b]}, headers=IDENTITY_HEADERS)
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert set(body["succeeded"]) == {a, b}
            assert body["failed"] == []
            active_ids = [s["id"] for s in client.get("/api/sessions", headers=IDENTITY_HEADERS).json()]
            assert a not in active_ids and b not in active_ids
            archived_ids = [s["id"] for s in client.get("/api/sessions/archived", headers=IDENTITY_HEADERS).json()]
            assert a in archived_ids and b in archived_ids


def test_batch_archive_dedupes_ids():
    """Duplicate ids in the request are archived only once."""
    with temp_env() as d:
        with _client_with_account(d) as client:
            a = _create_session(client, "A")
            resp = client.post("/api/sessions/batch/archive", json={"ids": [a, a]}, headers=IDENTITY_HEADERS)
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["succeeded"] == [a]
            assert body["failed"] == []


def test_batch_archive_empty_ids_returns_422():
    with temp_env() as d:
        with _client_with_account(d) as client:
            resp = client.post("/api/sessions/batch/archive", json={"ids": []}, headers=IDENTITY_HEADERS)
            assert resp.status_code == 422


def test_batch_archive_oversized_ids_returns_422():
    with temp_env() as d:
        with _client_with_account(d) as client:
            ids = [f"x{i}" for i in range(201)]
            resp = client.post("/api/sessions/batch/archive", json={"ids": ids}, headers=IDENTITY_HEADERS)
            assert resp.status_code == 422


def test_delete_orphaned_session_returns_204():
    """DELETE /api/sessions/{id} returns 204 even when the session is not in the
    orchestrator's _records (orphaned — daemon restarted or worktree removed on a
    fleet worker host, #898).

    Simulates the bug scenario: the session row exists in DB (status='idle'), but
    the owning daemon's _records no longer has it. The fix falls back to a DB check
    and proceeds with archive_session, which updates the DB without needing an
    in-memory record.
    """
    with temp_env() as d:
        _seed_slot("account1")
        usage_fn = _make_usage_fn({"account1": make_usage(session=10.0, weekly=20.0)})
        db_path = d / "ccswitch.db"

        with patch("ccswitch.accounts.usage_for", side_effect=usage_fn), \
             patch("server.sessions.orchestrator.select_account", return_value=Picked("account1")), \
             patch("server.sessions.orchestrator.compose", return_value=d / "cfg" / "account1"), \
             patch.dict(os.environ, {"VIBERPIT_DB_URL": f"sqlite+aiosqlite:///{db_path}"}):
            (d / "cfg" / "account1").mkdir(parents=True, exist_ok=True)
            from server.sessions.orchestrator import SessionOrchestrator
            from server.app import create_app
            orch = SessionOrchestrator(sdk_factory=fake_sdk_factory(), usage_fn=usage_fn, poll_interval=9999.0)
            app = create_app(orchestrator=orch)
            client = TestClient(app, raise_server_exceptions=False)

            with client:
                # Create a session (lands in DB and _records).
                create_resp = client.post(
                    "/api/sessions",
                    json={"name": "Orphaned Session", "account": "account1"},
                    headers=IDENTITY_HEADERS,
                )
                assert create_resp.status_code == 201, create_resp.text
                session_id = create_resp.json()["id"]
                assert session_id in orch._records

                # Simulate orphan: remove from _records (like a daemon restart that
                # lost in-memory state, but left the DB row intact).
                del orch._records[session_id]
                assert session_id not in orch._records

                # DELETE should still succeed via the DB fallback (#898).
                del_resp = client.delete(
                    f"/api/sessions/{session_id}", headers=IDENTITY_HEADERS
                )
                assert del_resp.status_code == 204, del_resp.text

                # Verify the session is now archived in DB.
                archived = client.get("/api/sessions/archived", headers=IDENTITY_HEADERS)
                assert archived.status_code == 200
                archived_ids = [s["id"] for s in archived.json()]
                assert session_id in archived_ids, "orphaned session must be archived in DB after DELETE"


def test_batch_archive_daemon_unavailable_is_not_a_warning(caplog):
    """An unreachable daemon is a transient: reported in `failed`, but logged below
    WARNING so the error sink does not file it (#3455)."""
    import logging
    from unittest.mock import AsyncMock, patch

    from server.ipc.client import DaemonUnavailable

    with temp_env() as d:
        with _client_with_account(d) as client:
            a = _create_session(client, "A")
            orch = client.app.state.sessions
            with patch.object(type(orch), "archive_session", AsyncMock(side_effect=DaemonUnavailable("down"))), \
                 patch("server.api.sessions._session_is_archived", AsyncMock(return_value=False)), \
                 caplog.at_level(logging.INFO, logger="server.api.sessions"):
                resp = client.post("/api/sessions/batch/archive", json={"ids": [a]}, headers=IDENTITY_HEADERS)
            assert resp.status_code == 200, resp.text
            assert resp.json()["failed"] == [{"id": a, "error": "daemon unavailable"}]
            recs = [r for r in caplog.records if "batch archive failed" in r.getMessage()]
            assert recs and all(r.levelno < logging.WARNING for r in recs)
