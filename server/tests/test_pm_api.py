"""PM registry API tests (spec §7, phase-1 routes).

One narrated flow (create → list → sync-now → edges) plus edge cases, in the
style of test_sdlc_api.py — reuse that module's fixtures.
"""
from __future__ import annotations

from server.tests._trust_ids import TONY_ID, TONY_ENTRY
from server.tests.pm_ownership_fixtures import identity_repositories, ownership_snapshot
import pytest





import os
import tempfile
from contextlib import contextmanager
from unittest.mock import patch


@pytest.fixture(autouse=True)
def canonical_mutation_repositories(monkeypatch):
    monkeypatch.setattr("server.automations.target_identity.resolve_repositories", identity_repositories)


IDENTITY_HEADERS = {"Tailscale-User-Login": "testuser@example.com"}


@contextmanager
def _client():
    from fastapi.testclient import TestClient
    from server.app import create_app
    from server.sessions.orchestrator import SessionOrchestrator
    from server.tests.fakes.fake_factory import fake_sdk_factory

    # Remote-sessiond vars are cleared globally in conftest.py
    # (_no_ambient_remote_daemon_config) so create_app() stays in-process.
    with tempfile.TemporaryDirectory() as tmp:
        db_url = f"sqlite+aiosqlite:///{tmp}/test.db"
        with patch.dict(os.environ, {"VIBERPIT_DB_URL": db_url,
                                     "VIBERPIT_DEV": "1",
                                     "VIBERPIT_TAILNET_ALLOWLIST": ""}):
            orch = SessionOrchestrator(sdk_factory=fake_sdk_factory())
            app = create_app(orchestrator=orch)
            # Pinned to worker so the primary-only control loops (backlog runner,
            # pm-sync, ...) never start: each ticks once immediately and its SQLite
            # commit can land between a request's read and write, failing the
            # upgrade with an instant "database is locked" (#3270). These tests
            # exercise the PM API, not the loops.
            with patch("server.sessions.orchestrator.daemon_role", lambda: "worker"):
                with TestClient(app, raise_server_exceptions=False) as c:
                    yield c


def test_project_lifecycle():
    """Narrated create → list → sync-now → 404 flow."""
    with _client() as c:
        # create
        resp = c.post("/api/pm/projects", json={
            "name": "KinDash",
            "repos": [{"repo": "steiner385/KinDash", "isPrimary": True}],
        }, headers=IDENTITY_HEADERS)
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["slug"] == "kindash"
        assert body["onboardingState"] == "registered"
        # create must return the full Project shape the frontend type requires
        assert body["repos"][0]["repo"] == "steiner385/KinDash"
        assert body["edges"] == []
        assert body["featureCount"] == 0
        assert body["workItemCount"] == 0

        # duplicate slug conflicts
        resp = c.post("/api/pm/projects", json={
            "name": "KinDash", "repos": [{"repo": "x/y"}]},
            headers=IDENTITY_HEADERS)
        assert resp.status_code == 409

        # empty repos rejected
        resp = c.post("/api/pm/projects", json={"name": "Norepo", "repos": []},
                      headers=IDENTITY_HEADERS)
        assert resp.status_code == 422

        # malformed owner/repo rejected — the GraphQL builders %-interpolate these
        # strings, so a quote/space/missing-slash must never reach persistence
        # (issue #973). Each is a distinct 422 with the invalid_repo error code.
        for bad in ('steiner385/Kin"Dash', "steiner385 / KinDash",
                    "no-slash", "steiner385/", "a/b/c"):
            resp = c.post("/api/pm/projects", json={
                "name": "Bad", "repos": [{"repo": bad}]}, headers=IDENTITY_HEADERS)
            assert resp.status_code == 422, f"{bad!r} should be rejected: {resp.text}"
            assert resp.json()["detail"]["error"] == "invalid_repo"

        # list carries repos + counts
        resp = c.get("/api/pm/projects", headers=IDENTITY_HEADERS)
        assert resp.status_code == 200
        items = resp.json()
        assert len(items) == 1
        proj = items[0]
        assert proj["repos"][0]["repo"] == "steiner385/KinDash"
        assert proj["workItemCount"] == 0
        assert proj["featureCount"] == 0

        # sync-now stamps the request and wakes the loop. No pm-sync loop runs in this
        # worker-role test, so the bounded wait ends and the answer says pending.
        with patch("server.api.pm.SYNC_NOW_WAIT_S", 0.0):
            resp = c.post("/api/pm/projects/kindash/sync", headers=IDENTITY_HEADERS)
        assert resp.status_code == 202
        assert resp.json()["requested"] is True
        assert resp.json()["status"] == "pending"

        # detail 404
        resp = c.get("/api/pm/projects/nope", headers=IDENTITY_HEADERS)
        assert resp.status_code == 404


def test_update_project_renames_name_slug_and_repoints_repo():
    """PATCH /projects/{slug}: name-only, slug rename (old slug 404s, new works),
    then a primary-repo repoint: the new repo is a fresh primary row and the old one
    is retained as retired (test_api_project_repos.py covers the lifecycle)."""
    with _client() as c:
        resp = c.post("/api/pm/projects", json={
            "name": "LakotaGrades",
            "repos": [{"repo": "steiner385/lakota-grades-mcp", "isPrimary": True}],
        }, headers=IDENTITY_HEADERS)
        assert resp.status_code == 201, resp.text

        # name only
        resp = c.patch("/api/pm/projects/lakotagrades", json={"name": "FridgeSheet"},
                       headers=IDENTITY_HEADERS)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["name"] == "FridgeSheet"
        assert body["slug"] == "lakotagrades"

        # slug rename
        resp = c.patch("/api/pm/projects/lakotagrades", json={"slug": "fridgesheet"},
                       headers=IDENTITY_HEADERS)
        assert resp.status_code == 200, resp.text
        assert resp.json()["slug"] == "fridgesheet"
        resp = c.get("/api/pm/projects/lakotagrades", headers=IDENTITY_HEADERS)
        assert resp.status_code == 404
        resp = c.get("/api/pm/projects/fridgesheet", headers=IDENTITY_HEADERS)
        assert resp.status_code == 200

        # repo repoint — the new primary starts with fresh backfill/sync bookkeeping
        resp = c.patch("/api/pm/projects/fridgesheet", json={"repo": "steiner385/fridgesheet"},
                       headers=IDENTITY_HEADERS)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["repos"][0]["repo"] == "steiner385/fridgesheet"
        assert body["repos"][0]["isPrimary"] is True
        assert body["repos"][0]["backfillDone"] is False
        assert body["repos"][0]["lastSyncedAt"] is None
        old = next(r for r in body["repos"] if r["repo"] == "steiner385/lakota-grades-mcp")
        assert old["retiredReason"] == "repointed" and old["isPrimary"] is False

        # repointing to the SAME repo again is a no-op, not an ownership conflict
        resp = c.patch("/api/pm/projects/fridgesheet", json={"repo": "steiner385/fridgesheet"},
                       headers=IDENTITY_HEADERS)
        assert resp.status_code == 200, resp.text

        # an empty patch (no fields) is a 200 no-op, not a 422
        resp = c.patch("/api/pm/projects/fridgesheet", json={}, headers=IDENTITY_HEADERS)
        assert resp.status_code == 200, resp.text


def test_update_project_renames_and_repoints_in_a_single_patch():
    """A combined name+slug+repo PATCH (the LakotaGrades -> FridgeSheet rename,
    as one request, not three) must not trip an ownership-conflict false
    positive: the repo re-check must not see this same request's own
    not-yet-committed slug write and mistake it for a concurrent change."""
    with _client() as c:
        resp = c.post("/api/pm/projects", json={
            "name": "LakotaGrades",
            "repos": [{"repo": "steiner385/lakota-grades-mcp", "isPrimary": True}],
        }, headers=IDENTITY_HEADERS)
        assert resp.status_code == 201, resp.text

        resp = c.patch("/api/pm/projects/lakotagrades", json={
            "name": "FridgeSheet", "slug": "fridgesheet", "repo": "steiner385/fridgesheet",
        }, headers=IDENTITY_HEADERS)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["name"] == "FridgeSheet"
        assert body["slug"] == "fridgesheet"
        assert body["repos"][0]["repo"] == "steiner385/fridgesheet"
        assert body["repos"][0]["isPrimary"] is True
        assert body["repos"][0]["backfillDone"] is False

        resp = c.get("/api/pm/projects/lakotagrades", headers=IDENTITY_HEADERS)
        assert resp.status_code == 404
        resp = c.get("/api/pm/projects/fridgesheet", headers=IDENTITY_HEADERS)
        assert resp.status_code == 200


def test_slug_rename_records_the_old_slug_as_an_alias():
    """#1881: the slug is how feature docs in OTHER repos name this product, and
    pm-sync rebuilds every outgoing edge from those docs — so a rename that only
    moves `slug` silently drops each inbound cross-product edge. The endpoint
    records the old slug so the stale doc reference keeps resolving.

    The alias is bookkeeping for link resolution, not a second way to address the
    product: the old slug still 404s on this API (pinned above), which is what
    keeps map-changes branch names and repo targets derived from one live slug.
    """
    from sqlalchemy import select

    from server.db import db_session
    from server.db.models import Project

    # Read through the app's OWN event loop (c.portal), like every other DB
    # assertion here: a second loop over the same aiosqlite pool is a race.
    def _former(c, slug: str) -> list[str] | None:
        async def go():
            async with db_session() as db:
                return (await db.execute(
                    select(Project).where(Project.slug == slug))).scalar_one().former_slugs
        return c.portal.call(go)

    with _client() as c:
        resp = c.post("/api/pm/projects", json={
            "name": "Alpha", "repos": [{"repo": "o/alpha", "isPrimary": True}]},
            headers=IDENTITY_HEADERS)
        assert resp.status_code == 201, resp.text
        assert _former(c, "alpha") is None  # nothing recorded until a rename happens

        resp = c.patch("/api/pm/projects/alpha", json={"slug": "bravo"},
                       headers=IDENTITY_HEADERS)
        assert resp.status_code == 200, resp.text
        assert _former(c, "bravo") == ["alpha"]

        # A name-only patch is not a rename.
        resp = c.patch("/api/pm/projects/bravo", json={"name": "Bravo!"},
                       headers=IDENTITY_HEADERS)
        assert resp.status_code == 200, resp.text
        assert _former(c, "bravo") == ["alpha"]

        # Renaming again appends, oldest first.
        resp = c.patch("/api/pm/projects/bravo", json={"slug": "charlie"},
                       headers=IDENTITY_HEADERS)
        assert resp.status_code == 200, resp.text
        assert _former(c, "charlie") == ["alpha", "bravo"]

        # Renaming back drops the re-adopted slug — it is live again, not former.
        resp = c.patch("/api/pm/projects/charlie", json={"slug": "alpha"},
                       headers=IDENTITY_HEADERS)
        assert resp.status_code == 200, resp.text
        assert _former(c, "alpha") == ["bravo", "charlie"]


def test_update_project_rejects_bad_input_and_conflicts():
    with _client() as c:
        for name in ("Alpha", "Beta"):
            resp = c.post("/api/pm/projects", json={
                "name": name, "repos": [{"repo": f"o/{name.lower()}"}]},
                headers=IDENTITY_HEADERS)
            assert resp.status_code == 201, resp.text

        # blank name
        resp = c.patch("/api/pm/projects/alpha", json={"name": "  "}, headers=IDENTITY_HEADERS)
        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "bad_name"

        # non-branch-safe slug (uppercase, spaces — the same SLUG_RE map-changes
        # branch names must satisfy)
        resp = c.patch("/api/pm/projects/alpha", json={"slug": "Not Safe"}, headers=IDENTITY_HEADERS)
        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "bad_slug"

        # slug already taken by another project
        resp = c.patch("/api/pm/projects/alpha", json={"slug": "beta"}, headers=IDENTITY_HEADERS)
        assert resp.status_code == 409
        assert resp.json()["detail"]["error"] == "slug_conflict"

        # malformed repo
        resp = c.patch("/api/pm/projects/alpha", json={"repo": "no-slash"}, headers=IDENTITY_HEADERS)
        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "invalid_repo"

        # repo already registered to another project
        resp = c.patch("/api/pm/projects/alpha", json={"repo": "o/beta"}, headers=IDENTITY_HEADERS)
        assert resp.status_code == 409
        assert resp.json()["detail"]["error"] == "ownership_conflict"

        # unknown project
        resp = c.patch("/api/pm/projects/nope", json={"name": "X"}, headers=IDENTITY_HEADERS)
        assert resp.status_code == 404


def test_update_project_refuses_slug_and_repo_changes_while_map_changes_is_open():
    from sqlalchemy import select

    from server.db import db_session
    from server.db.models import FeatureMapChange, Project

    with _client() as c:
        resp = c.post("/api/pm/projects", json={
            "name": "Gamma", "repos": [{"repo": "o/gamma", "isPrimary": True}]},
            headers=IDENTITY_HEADERS)
        assert resp.status_code == 201, resp.text

        async def _open_pointer():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "gamma"))).scalars().one()
                db.add(FeatureMapChange(
                    project_id=p.id, repo="o/gamma", branch="pm/map-changes-gamma",
                    pr_number=1, pr_url="https://github.com/o/gamma/pull/1", status="open"))
                await db.commit()
        c.portal.call(_open_pointer)

        resp = c.patch("/api/pm/projects/gamma", json={"slug": "delta"}, headers=IDENTITY_HEADERS)
        assert resp.status_code == 409
        assert resp.json()["detail"]["error"] == "open_map_changes"

        resp = c.patch("/api/pm/projects/gamma", json={"repo": "o/gamma2"}, headers=IDENTITY_HEADERS)
        assert resp.status_code == 409
        assert resp.json()["detail"]["error"] == "open_map_changes"

        # a name-only patch is unaffected — it does not touch the branch/repo
        resp = c.patch("/api/pm/projects/gamma", json={"name": "Gamma Two"}, headers=IDENTITY_HEADERS)
        assert resp.status_code == 200, resp.text


def test_policy_schema_and_project_policy_round_trip():
    with _client() as c:
        schema = c.get("/api/pm/policy-schema", headers=IDENTITY_HEADERS)
        assert schema.status_code == 200
        fields = {f["key"]: f for f in schema.json()}
        assert list(fields)[:2] == ["dispatch", "queue_min_status"]
        # The int fields publish their floor so the browser renders the same range
        # the server enforces, instead of hard-coding one (or none).
        assert fields["max_in_flight"]["min"] == 0      # 0 = paused, not unlimited
        # Spec 2026-09-20 D5/D8: Delivery → Capacity owns the pin and the cap
        # mode (the Roadmap card shows them read-only). ``weight`` was removed
        # from the schema entirely (D6, #2103).
        assert "weight" not in fields
        assert fields["max_in_flight"]["surface"] == "capacity"
        assert fields["max_in_flight"]["label"] == "Pin"
        assert fields["capacity_mode"]["surface"] == "capacity"
        assert fields["capacity_mode"]["label"] == "Cap mode"
        # Spec 2026-09-20 D13: the pipeline cap is nullable (blank = unlimited),
        # Capacity-owned, floor 0.
        assert fields["max_pipeline_prs"]["label"] == "Pipeline cap"
        assert fields["max_pipeline_prs"]["default"] is None
        assert fields["max_pipeline_prs"]["nullable"] is True
        assert fields["max_pipeline_prs"]["min"] == 0
        assert fields["max_pipeline_prs"]["surface"] == "capacity"
        assert fields["dispatch"]["surface"] == "config"
        assert fields["dispatch"]["deprecated"] is False
        # ``max_attempts`` is retired (plan 4a task 2): the ladder climbs on a
        # bounce instead of counting attempts against a flat cap.
        assert fields["ladder_top"]["choices"][-1] == "fable"
        assert fields["ladder_top"]["default"] == "fable"
        assert fields["dispatch"]["min"] is None
        assert fields["risk_tolerance"]["choices"] == ["cautious", "balanced", "bold"]
        assert fields["max_initiatives_in_flight"]["min"] == 0
        assert fields["unattended_model_floor"]["default"] == "none"

        r = c.post("/api/pm/projects", json={"name": "KinDash", "slug": "kindash",
                                             "repos": [{"repo": "cairnea/KinDash", "isPrimary": True}]},
                   headers=IDENTITY_HEADERS)
        assert r.status_code == 201, r.text
        assert r.json()["automationPolicy"] is None

        r = c.patch("/api/pm/projects/kindash/policy",
                    json={"policy": {"dispatch": "auto", "max_in_flight": 2}}, headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        pol = r.json()["automationPolicy"]
        assert pol["dispatch"] == "auto" and pol["max_in_flight"] == 2
        assert "queue_min_status" not in pol  # defaults are display/effective only
        assert c.get("/api/pm/projects/kindash", headers=IDENTITY_HEADERS).json()["automationPolicy"] == pol

        # A stale client (or a pre-#2103 stored row) still carrying ``weight`` is
        # accepted, not 422'd — and silently dropped, same as ``max_attempts``.
        r = c.patch("/api/pm/projects/kindash/policy", json={"policy": {"weight": 4}},
                    headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        pol2 = r.json()["automationPolicy"]
        assert "weight" not in pol2

        # Spec 2026-09-20 D13: the pipeline cap is nullable — a blank value is a
        # real None (unlimited), not coerced to 0; a negative cap still 422s.
        r = c.patch("/api/pm/projects/kindash/policy", json={"policy": {"max_pipeline_prs": 6}},
                    headers=IDENTITY_HEADERS)
        assert r.status_code == 200 and r.json()["automationPolicy"]["max_pipeline_prs"] == 6
        pol3 = r.json()["automationPolicy"]
        r = c.patch("/api/pm/projects/kindash/policy", json={"policy": {"max_pipeline_prs": None}},
                    headers=IDENTITY_HEADERS)
        assert r.status_code == 200 and r.json()["automationPolicy"]["max_pipeline_prs"] is None
        pol4 = r.json()["automationPolicy"]
        r = c.patch("/api/pm/projects/kindash/policy", json={"policy": {"max_pipeline_prs": -1}},
                    headers=IDENTITY_HEADERS)
        assert r.status_code == 422

        r = c.patch("/api/pm/projects/kindash/policy", json={"policy": {"dispatch": "turbo"}},
                    headers=IDENTITY_HEADERS)
        assert r.status_code == 422 and r.json()["detail"]["error"] == "bad_policy"
        r = c.patch("/api/pm/projects/kindash/policy", json={"policy": {"nope": 1}}, headers=IDENTITY_HEADERS)
        assert r.status_code == 422
        # A bare app login would trust a squatting USER of that name: 422 naming app/<slug>.
        r = c.patch("/api/pm/projects/kindash/policy",
                    json={"policy": {"trusted_authors": ["viberpit"]}}, headers=IDENTITY_HEADERS)
        assert r.status_code == 422 and r.json()["detail"]["error"] == "bad_policy"
        assert "app/viberpit" in r.json()["detail"]["message"]
        # #3147: a bare user login is bound to its GitHub user id on save; GitHub being
        # unreachable is a 502, never an unbound (untrusted) entry stored silently. The
        # conftest guard makes every real lookup fail like an outage.
        r = c.patch("/api/pm/projects/kindash/policy",
                    json={"policy": {"trusted_authors": [TONY_ENTRY]}}, headers=IDENTITY_HEADERS)
        assert r.status_code == 502 and r.json()["detail"]["error"] == "github_unavailable"

        async def _fake_resolve(login: str) -> int | None:
            return {"tony": 1234567}.get(login)
        with patch("server.pm.github_identity.resolve_github_user_id", _fake_resolve):
            r = c.patch("/api/pm/projects/kindash/policy",
                        json={"policy": {"trusted_authors": ["Tony", "app/renovate"]}},
                        headers=IDENTITY_HEADERS)
            assert r.status_code == 200, r.text
            bound = r.json()["automationPolicy"]
            assert bound["trusted_authors"] == ["tony#1234567", "app/renovate"]
            r = c.patch("/api/pm/projects/kindash/policy",
                        json={"policy": {"trusted_authors": ["nobody"]}}, headers=IDENTITY_HEADERS)
            assert r.status_code == 422 and "GitHub user 'nobody' not found" in \
                r.json()["detail"]["message"]
        # A below-minimum int is a server-side refusal, not a browser courtesy: a
        # stored ``-1`` cap reads as an unreachable ceiling in ``_refill``, i.e.
        # unlimited spawning for that product.
        r = c.patch("/api/pm/projects/kindash/policy",
                    json={"policy": {"dispatch": "auto", "max_in_flight": -1}},
                    headers=IDENTITY_HEADERS)
        assert r.status_code == 422 and r.json()["detail"]["error"] == "bad_policy"
        assert "minimum" in r.json()["detail"]["message"]
        # …while 0 is a legal, meaningful value (paused).
        r = c.patch("/api/pm/projects/kindash/policy",
                    json={"policy": {"dispatch": "auto", "max_in_flight": 0}},
                    headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        paused = r.json()["automationPolicy"]
        assert paused["max_in_flight"] == 0

        r = c.patch("/api/pm/projects/kindash/policy", json={"policy": None}, headers=IDENTITY_HEADERS)
        assert r.status_code == 200 and r.json()["automationPolicy"] is None
        assert c.patch("/api/pm/projects/nope/policy", json={"policy": {}},
                       headers=IDENTITY_HEADERS).status_code == 404

        # Every policy write is AUDITED with the acting identity and the validated
        # blob — who told the runner to start (or stop) working a product, and
        # what it was told, is the record an operator reconstructs a spawn from.
        # No GET /api/audit route exists, so read the rows the DB-side way
        # (the idiom in test_triage_undo_writes_audit_row).
        from sqlalchemy import select

        from server.db import db_session
        from server.db.models import AuditEvent

        async def _audits():
            async with db_session() as db:
                return (await db.execute(select(AuditEvent).where(
                    AuditEvent.type == "pm.project.policy"))).scalars().all()
        found = c.portal.call(_audits)
        # Seven accepted writes: the auto/2 policy, the deprecated-weight patch,
        # the pipeline-cap set (6) and clear (None), the bound trusted authors, the
        # paused (0) one and the clear. The rejected ones (bad enum, unknown key, below-minimum ints,
        # unknown slug) write nothing.
        assert [a.detail["policy"] for a in found] == [pol, pol2, pol3, pol4, bound, paused, None]
        assert {a.detail["slug"] for a in found} == {"kindash"}
        assert {a.identity for a in found} == {IDENTITY_HEADERS["Tailscale-User-Login"]}


def test_edges():
    """Create two projects, link with an edge, verify bad-kind/bad-dst 422/404, delete."""
    with _client() as c:
        for name in ("Alpha", "Beta"):
            resp = c.post("/api/pm/projects", json={
                "name": name, "repos": [{"repo": f"o/{name.lower()}"}]},
                headers=IDENTITY_HEADERS)
            assert resp.status_code == 201, resp.text

        resp = c.post("/api/pm/projects/alpha/edges", json={
            "dstSlug": "beta", "kind": "depends_on"},
            headers=IDENTITY_HEADERS)
        assert resp.status_code == 201, resp.text
        edge_id = resp.json()["id"]

        # bad kind → 422
        resp = c.post("/api/pm/projects/alpha/edges", json={
            "dstSlug": "beta", "kind": "bogus"},
            headers=IDENTITY_HEADERS)
        assert resp.status_code == 422

        # unknown dst → 404
        resp = c.post("/api/pm/projects/alpha/edges", json={
            "dstSlug": "ghost", "kind": "depends_on"},
            headers=IDENTITY_HEADERS)
        assert resp.status_code == 404

        # delete edge → 204
        resp = c.delete(f"/api/pm/projects/alpha/edges/{edge_id}",
                        headers=IDENTITY_HEADERS)
        assert resp.status_code == 204


# ---------------------------------------------------------------------------
# Phase-2 tests: onboarding wizard + propose-map/classify + triage
# ---------------------------------------------------------------------------



@contextmanager
def _client_with_stubbed_seams():
    """TestClient whose orchestrator PM seams are recorder stubs (no real
    sessions), mirroring test_pm_api._client but replacing the spawn seams."""
    from fastapi.testclient import TestClient
    from server.app import create_app
    from server.sessions.orchestrator import SessionOrchestrator
    from server.tests.fakes.fake_factory import fake_sdk_factory

    _clear = [
        "VIBERPIT_SESSIOND_ENDPOINT",
        "VIBERPIT_SESSIOND_SOCKET",
        "VIBERPIT_SESSIOND_HOST",
        "VIBERPIT_SESSIOND_PORT",
        "VIBERPIT_SESSIOND_CLIENT_CERT",
        "VIBERPIT_SESSIOND_CLIENT_KEY",
        "VIBERPIT_SESSIOND_CA",
    ]
    with tempfile.TemporaryDirectory() as tmp:
        db_url = f"sqlite+aiosqlite:///{tmp}/test.db"
        saved = {k: os.environ.pop(k, None) for k in _clear}
        try:
            with patch.dict(os.environ, {"VIBERPIT_DB_URL": db_url,
                                         "VIBERPIT_DEV": "1",
                                         "VIBERPIT_TAILNET_ALLOWLIST": ""}):
                orch = SessionOrchestrator(sdk_factory=fake_sdk_factory())

                async def _fake_spawn_map(slug, **_kwargs):
                    return type("R", (), {"id": "sess-map"})()

                async def _fake_spawn_constitution(slug, **_kwargs):
                    return type("R", (), {"id": "sess-constitution"})()

                async def _fake_classify_run(slug, **_kwargs):
                    return 3

                orch.pm_onboard_spawn_map = _fake_spawn_map   # type: ignore[method-assign]
                orch.pm_onboard_spawn_constitution = _fake_spawn_constitution  # type: ignore[method-assign]
                orch.pm_classify_run = _fake_classify_run     # type: ignore[method-assign]
                app = create_app(orchestrator=orch)
                with TestClient(app, raise_server_exceptions=False) as c:
                    yield c
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v


def _register(c, name, repo="o/r", primary=True):
    r = c.post("/api/pm/projects", json={
        "name": name, "repos": [{"repo": repo, "isPrimary": primary}]},
        headers=IDENTITY_HEADERS)
    assert r.status_code == 201, r.text
    return r.json()


def _seed_map_merged(c, slug):
    """Drive a project to map_merged with a feature + open unclassified items.

    Seeded through the app's OWN event loop (``c.portal``), like every other DB
    access in this module — see the note on :func:`_seed_one_pending`.
    """
    from server.db import db_session
    from sqlalchemy import select
    from server.db.models import Feature, Project, ProjectRepo, WorkItem

    async def _run():
        async with db_session() as db:
            p = (await db.execute(select(Project).where(
                Project.slug == slug))).scalar_one()
            p.onboarding_state = "map_merged"
            (await db.execute(select(ProjectRepo).where(
                ProjectRepo.project_id == p.id))).scalar_one().backfill_done = True
            db.add(Feature(project_id=p.id, slug="sessions", title="Sessions",
                           state="live", summary="Session mgr."))
            db.add(WorkItem(repo="o/r", number=1, kind="issue", title="x",
                            state="open", triage_state="unclassified"))
    c.portal.call(_run)


def test_onboarding_state_reflects_engine():
    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")
        r = c.get("/api/pm/projects/viberpit/onboarding", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        body = r.json()
        # Registered project with a repo but no backfill → await_backfill.
        assert body["state"] == "registered"
        assert body["action"]["type"] == "await_backfill"
        assert body["counts"]["repoCount"] == 1


def test_propose_map_conflicts_when_backfill_incomplete():
    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")
        r = c.post("/api/pm/projects/viberpit/propose-map", headers=IDENTITY_HEADERS)
        assert r.status_code == 409
        assert r.json()["detail"]["error"] == "backfill_incomplete"


# ---------------------------------------------------------------------------
# issue #2259 (item 2 of #2165): "propose constitution" onboarding session
# ---------------------------------------------------------------------------

def _set_constitution_status(c, slug, status):
    from server.db import db_session
    from sqlalchemy import select
    from server.db.models import Project

    async def _run():
        async with db_session() as db:
            p = (await db.execute(select(Project).where(
                Project.slug == slug))).scalar_one()
            p.constitution_status = status
    c.portal.call(_run)


def test_onboarding_never_offers_constitution_before_a_gap_is_known():
    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")
        r = c.get("/api/pm/projects/viberpit/onboarding", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        assert r.json()["offerConstitution"] is False


def test_onboarding_never_offers_constitution_before_the_map_is_merged():
    """A gap exists, but the project is still on the required ladder's earlier
    steps (registered) — the map is the prerequisite, not the constitution."""
    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")
        _set_constitution_status(c, "viberpit", "missing")
        r = c.get("/api/pm/projects/viberpit/onboarding", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        assert r.json()["state"] == "registered"
        assert r.json()["offerConstitution"] is False


def test_onboarding_offers_constitution_once_map_merged_and_gap_exists():
    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")
        _seed_map_merged(c, "viberpit")
        _set_constitution_status(c, "viberpit", "template")
        r = c.get("/api/pm/projects/viberpit/onboarding", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        assert r.json()["state"] == "map_merged"
        assert r.json()["offerConstitution"] is True


def test_onboarding_never_offers_constitution_once_ratified():
    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")
        _seed_map_merged(c, "viberpit")
        # constitution_status stays None: pm-sync classified it as ratified.
        r = c.get("/api/pm/projects/viberpit/onboarding", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        assert r.json()["offerConstitution"] is False


def test_propose_constitution_409_when_no_governance_gap():
    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")
        _seed_map_merged(c, "viberpit")
        r = c.post("/api/pm/projects/viberpit/propose-constitution", headers=IDENTITY_HEADERS)
        assert r.status_code == 409
        assert r.json()["detail"]["error"] == "no_governance_gap"


def test_propose_constitution_spawns_and_audits():
    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")
        _seed_map_merged(c, "viberpit")
        _set_constitution_status(c, "viberpit", "no_version_footer")
        r = c.post("/api/pm/projects/viberpit/propose-constitution", headers=IDENTITY_HEADERS)
        assert r.status_code == 202, r.text
        assert r.json()["sessionId"] == "sess-constitution"


def test_classify_409_when_not_eligible():
    """Classify guard: 409 with error=map_not_merged when state is 'registered'."""
    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")
        r = c.post("/api/pm/projects/viberpit/classify", headers=IDENTITY_HEADERS)
        assert r.status_code == 409
        assert r.json()["detail"]["error"] == "map_not_merged"


def test_advance_map_transitions_state():
    """advance-map: 200 in map_proposed → onboardingState becomes map_merged;
    409 when state is wrong; classify becomes available after."""
    from server.db import db_session
    from sqlalchemy import select
    from server.db.models import Feature, Project, ProjectRepo

    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")

        # Must be in map_proposed — 409 when still registered
        r = c.post("/api/pm/projects/viberpit/advance-map", headers=IDENTITY_HEADERS)
        assert r.status_code == 409
        assert r.json()["detail"]["error"] == "not_map_proposed"

        # Force state to map_proposed + backfill_done, with one feature indexed
        # from the default branch (the merged map).
        async def _set_proposed():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                p.onboarding_state = "map_proposed"
                (await db.execute(select(ProjectRepo).where(
                    ProjectRepo.project_id == p.id))).scalar_one().backfill_done = True
                db.add(Feature(project_id=p.id, slug="sessions", title="Sessions",
                               state="live", commit_sha="abc123"))
        c.portal.call(_set_proposed)

        # advance succeeds
        r = c.post("/api/pm/projects/viberpit/advance-map", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        assert r.json()["onboardingState"] == "map_merged"

        # DB reflects the new state
        async def _check():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                assert p.onboarding_state == "map_merged"
        c.portal.call(_check)


def test_advance_map_409_when_unindexed_docs_exist():
    """A merged map with a doc pm-sync could not parse must not silently pass
    as complete (issue #2166): the caller sees the error and the paths, and
    the state stays map_proposed until the next sync pass clears it."""
    from server.db import db_session
    from sqlalchemy import select
    from server.db.models import Project, ProjectRepo

    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")

        async def _set_proposed_with_unindexed():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                p.onboarding_state = "map_proposed"
                p.unindexed_docs = [{"path": "docs/product/features/bad.md",
                                     "error": "unterminated frontmatter fence"}]
                (await db.execute(select(ProjectRepo).where(
                    ProjectRepo.project_id == p.id))).scalar_one().backfill_done = True
        c.portal.call(_set_proposed_with_unindexed)

        r = c.post("/api/pm/projects/viberpit/advance-map", headers=IDENTITY_HEADERS)
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["error"] == "unindexed_docs"
        assert "docs/product/features/bad.md" in detail["message"]

        async def _check_still_proposed():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                assert p.onboarding_state == "map_proposed"
        c.portal.call(_check_still_proposed)


def test_advance_map_409_when_no_feature_indexed_from_default_branch():
    """Tapping "Map merged → continue" before the map PR is merged (hedgerow,
    2026-12-15: advance-map 12 s after propose-map, while the synthesis
    session had not even opened its PR) must not strand the product in
    map_merged with zero features. A feature that exists only on an open
    PR (no commit_sha) does not count either — the same rule pm-sync's own
    map_merged auto-advance applies."""
    from server.db import db_session
    from sqlalchemy import select
    from server.db.models import Feature, Project, ProjectRepo

    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")

        async def _set_proposed_unmerged():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                p.onboarding_state = "map_proposed"
                (await db.execute(select(ProjectRepo).where(
                    ProjectRepo.project_id == p.id))).scalar_one().backfill_done = True
                db.add(Feature(project_id=p.id, slug="proposed-only", title="P",
                               state="proposed", commit_sha=None))
        c.portal.call(_set_proposed_unmerged)

        r = c.post("/api/pm/projects/viberpit/advance-map", headers=IDENTITY_HEADERS)
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["error"] == "map_not_indexed"
        assert "merge" in detail["message"]

        async def _check_still_proposed():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                assert p.onboarding_state == "map_proposed"
        c.portal.call(_check_still_proposed)


def test_classify_dispatches_and_is_idempotent():
    # Full narrated flow: register → force map_merged → classify → accept.
    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")
        _seed_map_merged(c, "viberpit")

        r = c.post("/api/pm/projects/viberpit/classify", headers=IDENTITY_HEADERS)
        assert r.status_code == 202, r.text
        assert r.json()["dispatched"] == 3


def test_triage_accept_and_reject_flow():
    from server.db import db_session
    from sqlalchemy import select
    from server.db.models import (
        Feature, Project, TriageProposal, WorkItem)

    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")

        async def _seed_props():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                f = Feature(project_id=p.id, slug="sessions", title="Sessions",
                            state="live")
                w1 = WorkItem(repo="o/r", number=1, kind="issue", title="a",
                              state="open", triage_state="proposed")
                w2 = WorkItem(repo="o/r", number=2, kind="issue", title="b",
                              state="open", triage_state="proposed")
                db.add_all([f, w1, w2])
                await db.flush()
                db.add(TriageProposal(work_item_id=w1.id, proposed_feature_id=f.id,
                                      reach=3, impact=2, effort=1, confidence=2,
                                      rationale="fits", confidence_level="high",
                                      status="pending"))
                db.add(TriageProposal(work_item_id=w2.id, no_fit_suggestion="billing",
                                      rationale="no fit", confidence_level="low",
                                      status="pending"))
        c.portal.call(_seed_props)

        listed = c.get("/api/pm/triage", headers=IDENTITY_HEADERS)
        assert listed.status_code == 200, listed.text
        items = listed.json()
        assert len(items) == 2
        accept_id = next(i["id"] for i in items if i["proposedFeatureSlug"] == "sessions")
        reject_id = next(i["id"] for i in items if i["noFitSuggestion"] == "billing")

        # accept copies onto the overlay
        r = c.post(f"/api/pm/triage/{accept_id}/accept", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text

        # reject parks the item as an owner-action hold by the rejecting person
        r = c.post(f"/api/pm/triage/{reject_id}/reject", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        rejected_wid = r.json()["workItemId"]
        # no GET /api/pm/work-items/{id} route exists — read the item back through
        # the overlay's empty-PATCH read-through instead.
        wi = c.patch(f"/api/pm/work-items/{rejected_wid}/overlay", json={},
                     headers=IDENTITY_HEADERS)
        assert wi.status_code == 200, wi.text
        assert wi.json()["holdKind"] == "owner_action"
        assert wi.json()["holdBy"] == "testuser@example.com"

        # double-accept the already-resolved proposal → 409
        r = c.post(f"/api/pm/triage/{accept_id}/accept", headers=IDENTITY_HEADERS)
        assert r.status_code == 409

        async def _check():
            async with db_session() as db:
                w1 = (await db.execute(select(WorkItem).where(
                    WorkItem.number == 1))).scalar_one()
                w2 = (await db.execute(select(WorkItem).where(
                    WorkItem.number == 2))).scalar_one()
                assert w1.triage_state == "classified"
                assert w1.feature_id is not None and w1.impact == 2
                # classified_by is the constant "human", NOT the tailnet identity.
                assert w1.classified_by == "human"
                assert w2.hold_kind == "owner_action"
                assert w2.hold_by == "testuser@example.com"
        c.portal.call(_check)


def test_triage_accept_applies_edits_body():
    """An optional {edits} body overrides copied overlay values (the shared
    apply_accept helper); this is what phase-3 edit-then-accept relies on."""
    from server.db import db_session
    from sqlalchemy import select
    from server.db.models import (
        Feature, Project, TriageProposal, WorkItem)

    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")

        async def _seed_one():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                f = Feature(project_id=p.id, slug="sessions", title="Sessions",
                            state="live")
                w = WorkItem(repo="o/r", number=1, kind="issue", title="a",
                             state="open", triage_state="proposed")
                db.add_all([f, w])
                await db.flush()
                db.add(TriageProposal(work_item_id=w.id, proposed_feature_id=f.id,
                                      reach=3, impact=2, effort=1, confidence=2,
                                      rationale="fits", confidence_level="high",
                                      status="pending"))
        c.portal.call(_seed_one)

        listed = c.get("/api/pm/triage", headers=IDENTITY_HEADERS).json()
        pid = listed[0]["id"]
        r = c.post(f"/api/pm/triage/{pid}/accept",
                   json={"edits": {"impact": 5, "effort": 4}},
                   headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        assert r.json()["triageState"] == "classified"

        async def _check():
            async with db_session() as db:
                w = (await db.execute(select(WorkItem).where(
                    WorkItem.number == 1))).scalar_one()
                assert w.impact == 5 and w.effort == 4      # edits applied
                assert w.reach == 3                          # untouched copy
                assert w.classified_by == "human"
        c.portal.call(_check)


def test_triage_accept_unknown_404():
    with _client_with_stubbed_seams() as c:
        r = c.post("/api/pm/triage/nope/accept", headers=IDENTITY_HEADERS)
        assert r.status_code == 404


# ---------------------------------------------------------------------------
# Regression: phase-2 routes must work when app.state.orchestrator is None
# (i.e. remote/edge mode where app.state.sessions is the only adapter).
# ---------------------------------------------------------------------------

def test_phase2_routes_work_when_orchestrator_is_none():
    """Regression: phase-2 routes must NOT raise AttributeError when
    app.state.orchestrator is None (remote/edge mode). Before the fix all three
    routes accessed request.app.state.orchestrator and 500'd on the edge.

    The lifespan must complete before we can null out orchestrator, so we use
    _client_with_stubbed_seams (which passes a real SessionOrchestrator) and then
    set app.state.orchestrator=None INSIDE the 'with' block (after startup), which
    is the exact runtime state of a remote/edge process mid-request."""
    with _client_with_stubbed_seams() as c:
        # Null out orchestrator to simulate remote/edge mid-request state.
        # The TestClient is already running; lifespan completed successfully.
        # The three phase-2 routes previously read app.state.orchestrator directly
        # and would raise AttributeError here — now they must read app.state.sessions.
        app = c.app  # type: ignore[attr-defined]
        saved_orch = app.state.orchestrator
        app.state.orchestrator = None  # type: ignore[assignment]
        try:
            # Create a project via the session-agnostic phase-1 route.
            resp = c.post("/api/pm/projects", json={
                "name": "Edge Test",
                "repos": [{"repo": "o/edge-test", "isPrimary": True}],
            }, headers=IDENTITY_HEADERS)
            assert resp.status_code == 201, resp.text
            proj_slug = resp.json()["slug"]  # let the server derive the slug

            # GET /onboarding — before fix: AttributeError('NoneType' has no attribute
            # 'pm_onboarding_counts') → 500; after fix: 200 from app.state.sessions.
            r = c.get(f"/api/pm/projects/{proj_slug}/onboarding", headers=IDENTITY_HEADERS)
            assert r.status_code == 200, (
                f"Expected 200 from /onboarding with orchestrator=None but got "
                f"{r.status_code}: {r.text}"
            )
            body = r.json()
            assert "state" in body and "action" in body and "counts" in body

            # POST /propose-map — before fix: same AttributeError → 500; after fix: 409
            # (backfill_incomplete) because no repos have backfill_done=True.
            r = c.post(f"/api/pm/projects/{proj_slug}/propose-map", headers=IDENTITY_HEADERS)
            assert r.status_code == 409, (
                f"Expected 409 backfill_incomplete with orchestrator=None but got "
                f"{r.status_code}: {r.text}"
            )
            assert r.json()["detail"]["error"] == "backfill_incomplete"

            # POST /classify — before fix: AttributeError → 500; after fix: 409
            # (map_not_merged) because onboarding_state is 'registered'.
            r = c.post(f"/api/pm/projects/{proj_slug}/classify", headers=IDENTITY_HEADERS)
            assert r.status_code == 409, (
                f"Expected 409 map_not_merged with orchestrator=None but got "
                f"{r.status_code}: {r.text}"
            )
            assert r.json()["detail"]["error"] == "map_not_merged"
        finally:
            # Restore the orchestrator so the lifespan shutdown path can clean up.
            app.state.orchestrator = saved_orch


def test_remote_pm_onboarding_counts_returns_dataclass():
    """Regression: RemoteOrchestrator.pm_onboarding_counts must return a
    ProjectOnboardingView (not a raw dict). Before the fix, the API consumed
    view.state / view.repo_count via attribute access → AttributeError on a dict."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from server.sessions.remote import RemoteOrchestrator
    from server.pm.onboarding import ProjectOnboardingView

    rpc_result = {
        "state": "syncing",
        "repo_count": 2,
        "backfill_done_count": 1,
        "feature_count": 0,
        "open_unclassified_count": 0,
        "pending_proposal_count": 0,
    }

    client = MagicMock()
    client.call = AsyncMock(return_value=rpc_result)
    remote = RemoteOrchestrator(client)

    view = asyncio.run(remote.pm_onboarding_counts("proj-123"))

    assert isinstance(view, ProjectOnboardingView), (
        f"Expected ProjectOnboardingView, got {type(view).__name__} — "
        "dict was returned (the pre-fix bug)"
    )
    assert view.state == "syncing"
    assert view.repo_count == 2
    assert view.backfill_done_count == 1
    # Verify attribute access works — this is what the API does; a dict would raise
    # AttributeError here, which is exactly the second defect being fixed.
    assert view.pending_proposal_count == 0


# ---------------------------------------------------------------------------
# Phase-3 tests: accept-bulk, overlay PATCH, drift re-propose, projectSlug
# ---------------------------------------------------------------------------


def _seed_one_pending(c, *, feature_slug=None, no_fit_suggestion=None, repo="o/r",
                      number=1, project_slug="viberpit"):
    """Seed (optionally) a Feature plus a WorkItem and a pending TriageProposal
    against the already-registered project. Returns (proposalId, workItemId).

    Seeded through the app's OWN event loop (same idiom as
    test_cicd_findings_api._seed). A bare ``asyncio.run(_run())`` runs on a throwaway
    loop while the app holds the module-level ``server.db._engine`` on the TestClient
    portal loop. Both share one AsyncAdaptedQueuePool, and that pool's
    ``asyncio.Queue`` binds to whichever loop first *awaits* a checkout —
    ``get_nowait()`` never checks loop affinity, which is why an idle pool tolerates
    the cross-loop seed. Once the orchestrator's control loops saturate the
    5-connection pool at startup, the foreign-loop checkout has to await and dies with
    "Queue ... is bound to a different event loop".
    """
    from sqlalchemy import select

    from server.db import db_session
    from server.db.models import Feature, Project, TriageProposal, WorkItem

    async def _run():
        async with db_session() as db:
            p = (await db.execute(select(Project).where(
                Project.slug == project_slug))).scalar_one()
            feat = None
            if feature_slug:
                feat = Feature(project_id=p.id, slug=feature_slug,
                               title=feature_slug, state="live")
                db.add(feat)
                await db.flush()
            # The approve-escalation tap refuses an untrusted author (fail-closed).
            p.automation_policy = {**(p.automation_policy or {}), "trusted_authors": [TONY_ENTRY]}
            w = WorkItem(repo=repo, number=number, kind="issue", title="Fix",
                         state="open", triage_state="unclassified", author="tony", author_id=TONY_ID)
            db.add(w)
            await db.flush()
            tp = TriageProposal(
                work_item_id=w.id, rationale="looks like sessions",
                reach=3, impact=2, effort=1, confidence=2, status="pending",
                proposed_feature_id=(feat.id if feat and not no_fit_suggestion
                                     else None),
                no_fit_suggestion=no_fit_suggestion)
            db.add(tp)
            await db.flush()
            return tp.id, w.id
    return c.portal.call(_run)


def _set_item_state(c, wid, state, *, proposal_age_days=None):
    from datetime import datetime, timedelta, timezone

    from server.db import db_session
    from server.db.models import TriageProposal, WorkItem
    from sqlalchemy import select

    async def _run():
        async with db_session() as db:
            (await db.get(WorkItem, wid)).state = state
            if proposal_age_days is not None:
                for p in (await db.execute(select(TriageProposal).where(
                        TriageProposal.work_item_id == wid))).scalars():
                    p.created_at = datetime.now(timezone.utc) - timedelta(days=proposal_age_days)
    c.portal.call(_run)


def test_triage_dismiss_resolves_without_a_hold_and_is_undoable():
    """#2683: a dismiss is "no decision to make here" — the proposal resolves
    ``dismissed``, the item gets NO hold and NO feature, is not re-proposed, and
    the undo window restores it exactly like a reject."""
    with _client() as c:
        _register(c, "viberpit", repo="o/r")
        pid, wid = _seed_one_pending(c, feature_slug="sessions")
        pre = c.patch(f"/api/pm/work-items/{wid}/overlay", json={},
                      headers=IDENTITY_HEADERS).json()
        r = c.post(f"/api/pm/triage/{pid}/dismiss", json={"reason": "noise"},
                   headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        assert r.json() == {"id": pid, "status": "dismissed", "workItemId": wid}
        after = c.patch(f"/api/pm/work-items/{wid}/overlay", json={},
                        headers=IDENTITY_HEADERS).json()
        assert after["holdKind"] is None and after["featureId"] is None
        assert after["triageState"] != "unclassified"     # the classify loop won't re-propose
        assert all(p["id"] != pid for p in c.get("/api/pm/triage",
                                                 headers=IDENTITY_HEADERS).json())
        # already resolved → 409; unknown → 404; a bare POST (no body) works too
        assert c.post(f"/api/pm/triage/{pid}/dismiss",
                      headers=IDENTITY_HEADERS).status_code == 409
        assert c.post("/api/pm/triage/nope/dismiss", headers=IDENTITY_HEADERS).status_code == 404
        r = c.post(f"/api/pm/triage/{pid}/undo", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "pending"
        back = c.patch(f"/api/pm/work-items/{wid}/overlay", json={},
                       headers=IDENTITY_HEADERS).json()
        assert back["triageState"] == pre["triageState"]
        assert back["classifiedBy"] == pre["classifiedBy"]

        async def _audits():
            from sqlalchemy import select

            from server.db import db_session
            from server.db.models import AuditEvent
            async with db_session() as db:
                return [(a.identity, a.detail) for a in (await db.execute(select(AuditEvent).where(
                    AuditEvent.type == "pm.triage.dismiss"))).scalars()]
        assert c.portal.call(_audits) == [
            ("testuser@example.com", {"proposalId": pid, "workItemId": wid,
                                      "reason": "noise", "decidedBy": "human"})]


def test_triage_undo_refuses_while_the_item_is_closed():
    """Undo would put back a pending proposal no list shows (closed items are
    filtered out) — an unreachable row. Refused with 409 ``item_closed`` until
    the item reopens."""
    with _client() as c:
        _register(c, "viberpit", repo="o/r")
        pid, wid = _seed_one_pending(c, feature_slug="sessions")
        _set_item_state(c, wid, "closed")

        async def _auto_dismiss():
            from server.sessions.orchestrator import SessionOrchestrator
            bare = SessionOrchestrator.__new__(SessionOrchestrator)   # seams use db_session only
            return await bare._pm_triage_auto_dismiss(pid, "item_closed")
        assert c.portal.call(_auto_dismiss) is True
        r = c.post(f"/api/pm/triage/{pid}/undo", headers=IDENTITY_HEADERS)
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["error"] == "item_closed"
        _set_item_state(c, wid, "open")
        r = c.post(f"/api/pm/triage/{pid}/undo", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        assert any(p["id"] == pid for p in c.get("/api/pm/triage",
                                                 headers=IDENTITY_HEADERS).json())


def test_a_bot_artifact_set_aside_is_undoable_through_the_inbox_undo():
    from server.automations.pm_triage import PendingItemView

    with _client() as c:
        _register(c, "viberpit", repo="o/r")
        _, wid = _seed_one_pending(c, number=5)

        async def _drop_proposal_and_set_aside():
            from sqlalchemy import delete

            from server.db import db_session
            from server.db.models import TriageProposal
            async with db_session() as db:
                await db.execute(delete(TriageProposal).where(
                    TriageProposal.work_item_id == wid))
            item = PendingItemView(repo="o/r", number=5, kind="issue", title="Fix", body="",
                                   labels=(), linked_issue_numbers=(), author="dependabot[bot]",
                                   product_slug="viberpit")
            from server.sessions.orchestrator import SessionOrchestrator
            bare = SessionOrchestrator.__new__(SessionOrchestrator)   # seams use db_session only
            assert await bare._pm_triage_mark_ignored(item) is True
            async with db_session() as db:
                from sqlalchemy import select
                return (await db.execute(select(TriageProposal.id).where(
                    TriageProposal.work_item_id == wid))).scalar_one()
        pid = c.portal.call(_drop_proposal_and_set_aside)
        r = c.post(f"/api/pm/triage/{pid}/undo", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        rows = {p["id"]: p for p in c.get("/api/pm/triage", headers=IDENTITY_HEADERS).json()}
        assert rows[pid]["status"] == "pending"


def test_triage_dismiss_bulk_reports_per_id():
    with _client() as c:
        _register(c, "viberpit", repo="o/r")
        p1, _ = _seed_one_pending(c, feature_slug="sessions", number=1)
        p2, _ = _seed_one_pending(c, number=2)
        assert c.post(f"/api/pm/triage/{p2}/accept", headers=IDENTITY_HEADERS).status_code == 200
        r = c.post("/api/pm/triage/dismiss-bulk", json={"ids": [p1, p2, "ghost"]},
                   headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["dismissed"] == 1
        by_id = {row["id"]: row for row in body["results"]}
        assert by_id[p1] == {"id": p1, "ok": True}
        assert by_id[p2]["ok"] is False and by_id[p2]["error"] == "not_pending"
        assert by_id["ghost"] == {"id": "ghost", "ok": False, "error": "not_found"}


def test_triage_list_drops_pending_proposals_for_closed_items_and_carries_item_state():
    with _client() as c:
        _register(c, "viberpit", repo="o/r")
        open_pid, _ = _seed_one_pending(c, feature_slug="sessions", number=1)
        closed_pid, closed_wid = _seed_one_pending(c, number=2)
        merged_pid, merged_wid = _seed_one_pending(c, number=3)
        _set_item_state(c, closed_wid, "closed")
        _set_item_state(c, merged_wid, "merged")
        for params in ({}, {"pendingOnly": "true"}):
            rows = c.get("/api/pm/triage", params=params, headers=IDENTITY_HEADERS).json()
            assert [r["id"] for r in rows] == [open_pid]
            assert rows[0]["itemState"] == "open"
        assert closed_pid and merged_pid


def test_roadmap_health_stale_inbox_ignores_proposals_for_closed_items():
    with _client() as c:
        _register(c, "viberpit", repo="o/r")
        _, open_wid = _seed_one_pending(c, feature_slug="sessions", number=1)
        _, closed_wid = _seed_one_pending(c, number=2)
        _set_item_state(c, open_wid, "open", proposal_age_days=60)
        _set_item_state(c, closed_wid, "closed", proposal_age_days=60)
        health = c.get("/api/pm/projects/viberpit/health", headers=IDENTITY_HEADERS)
        assert health.status_code == 200, health.text
        assert health.json()["staleInbox"] == 1


def test_accept_bulk_copies_overlay():
    """accept-bulk runs the SAME copy-onto-overlay path as single-accept and
    reports per-id outcomes in a 200 aggregate."""
    from sqlalchemy import select

    from server.db import db_session
    from server.db.models import WorkItem

    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        pid, wid = _seed_one_pending(c, feature_slug="sessions")

        r = c.post("/api/pm/triage/accept-bulk",
                   json={"ids": [pid, "ghost"]}, headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["accepted"] == 1
        by_id = {x["id"]: x for x in body["results"]}
        assert by_id[pid]["ok"] is True
        assert by_id["ghost"]["ok"] is False
        assert by_id["ghost"]["error"] == "not_found"

        # re-accepting an already-accepted proposal is not_pending, not a 500
        r2 = c.post("/api/pm/triage/accept-bulk", json={"ids": [pid]},
                    headers=IDENTITY_HEADERS)
        assert r2.status_code == 200, r2.text
        assert r2.json()["accepted"] == 0
        assert r2.json()["results"][0]["error"] == "not_pending"

        async def _check():
            async with db_session() as db:
                w = (await db.execute(select(WorkItem).where(
                    WorkItem.id == wid))).scalar_one()
                assert w.triage_state == "classified"
                assert w.classified_by == "human"
                assert w.feature_id is not None
                assert (w.reach, w.impact, w.effort, w.confidence) == (3, 2, 1, 2)
        c.portal.call(_check)

        # the accepted proposal has left the pending queue
        listed = c.get("/api/pm/triage", headers=IDENTITY_HEADERS)
        assert listed.status_code == 200
        assert [i["id"] for i in listed.json()] == []


def test_overlay_patch_manual_classify():
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")

        r = c.patch(f"/api/pm/work-items/{wid}/overlay",
                    json={"reach": 5, "triageState": "classified"},
                    headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["reach"] == 5
        assert body["triageState"] == "classified"
        # classified_by is the actor's identity, not a blanket "human" (spec §8).
        assert body["classifiedBy"] == "testuser@example.com"
        assert body["classifiedAt"] is not None

        bad = c.patch(f"/api/pm/work-items/{wid}/overlay",
                      json={"triageState": "bogus"}, headers=IDENTITY_HEADERS)
        assert bad.status_code == 422
        assert bad.json()["detail"]["error"] == "bad_triage_state"

        missing = c.patch("/api/pm/work-items/nope/overlay",
                          json={"reach": 1}, headers=IDENTITY_HEADERS)
        assert missing.status_code == 404
        assert missing.json()["detail"]["error"] == "not_found"

        bad_feat = c.patch(f"/api/pm/work-items/{wid}/overlay",
                           json={"featureId": "ghost"}, headers=IDENTITY_HEADERS)
        assert bad_feat.status_code == 404
        assert bad_feat.json()["detail"]["error"] == "feature_not_found"


#: An unattributed agent-class caller (spec §8). The LAN-open guest that used to stand
#: for one is gone (#1410: no unidentified caller in any tier), but ``lan@local`` still
#: classifies as agent for the rows it authored, and a loopback peer asserts it like any
#: tailnet identity — so the actor rules under test see the same actor they always did.
AGENT_HEADERS = {"Tailscale-User-Login": "lan@local"}


def test_overlay_owner_evidence_hold_by_a_person_carries_the_reason_as_the_request():
    """#3113: a person asks the owner for evidence through the overlay; the reason is
    the request, and the hold reads back as an ``owner_evidence`` ask."""
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")
        r = c.patch(f"/api/pm/work-items/{wid}/overlay",
                    json={"holdKind": "owner_evidence",
                          "holdReason": "Photograph the wall on the kitchen tablet"},
                    headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        assert r.json()["holdKind"] == "owner_evidence"
        from server.db import db_session
        from server.db.models import WorkItem

        async def _detail():
            async with db_session() as db:
                return (await db.get(WorkItem, wid)).hold_detail
        assert c.portal.call(_detail)["request"] == "Photograph the wall on the kitchen tablet"


def test_overlay_hold_by_person_any_kind_with_audit():
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")
        r = c.patch(f"/api/pm/work-items/{wid}/overlay",
                    json={"holdKind": "owner_action", "holdReason": "needs the owner's keyring"},
                    headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["holdKind"] == "owner_action"
        assert body["holdReason"] == "needs the owner's keyring"
        assert body["holdBy"] == "testuser@example.com"
        assert body["holdSetAt"] is not None
        assert body["classifiedBy"] == "testuser@example.com"
        # reason is mandatory
        bad = c.patch(f"/api/pm/work-items/{wid}/overlay",
                      json={"holdKind": "evidence"}, headers=IDENTITY_HEADERS)
        assert bad.status_code == 422
        assert bad.json()["detail"]["error"] == "hold_reason_required"
        # clear
        r = c.patch(f"/api/pm/work-items/{wid}/overlay", json={"clearHold": True},
                    headers=IDENTITY_HEADERS)
        assert r.status_code == 200 and r.json()["holdKind"] is None
        from server.db import db_session
        from sqlalchemy import select
        from server.db.models import AuditEvent

        async def _types():
            async with db_session() as db:
                return [(e.type, e.detail, e.via) for e in (await db.execute(
                    select(AuditEvent).where(AuditEvent.type.like("pm.hold.%"))
                    .order_by(AuditEvent.at))).scalars().all()]
        events = c.portal.call(_types)
        assert [t for t, _, _ in events] == ["pm.hold.set", "pm.hold.release"]
        assert events[0][1]["kind"] == "owner_action" and events[0][1]["actorClass"] == "person"
        # ONE release audit shape across both API paths (F5): every release names
        # the signal that ended the hold, and an API release is ``via="api"``.
        from server.pm.holds import RELEASE_SIGNALS
        assert events[1][1]["signal"] == "overlay" and "overlay" in RELEASE_SIGNALS
        assert events[1][2] == "api"


def test_overlay_hold_by_loopback_caller_is_limited_and_never_human():
    with _client() as c:
        c.headers.update(AGENT_HEADERS)
        _register(c, "Viberpit", repo="o/r")
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")
        # AGENT_HEADERS → lan@local, an agent-class actor
        r = c.patch(f"/api/pm/work-items/{wid}/overlay",
                    json={"holdKind": "evidence", "holdReason": "correlate with #2"})
        assert r.status_code == 200, r.text
        assert r.json()["holdBy"] == "lan@local"
        assert r.json()["classifiedBy"] == "lan@local"
        refused = c.patch(f"/api/pm/work-items/{wid}/overlay",
                          json={"holdKind": "owner_action", "holdReason": "park it"})
        assert refused.status_code == 422
        assert refused.json()["detail"]["error"] == "hold_not_permitted"
        # a person parks it; the loopback caller cannot release that
        r = c.patch(f"/api/pm/work-items/{wid}/overlay",
                    json={"holdKind": "owner_action", "holdReason": "owner only"},
                    headers=IDENTITY_HEADERS)
        assert r.status_code == 200
        refused = c.patch(f"/api/pm/work-items/{wid}/overlay", json={"clearHold": True})
        assert refused.status_code == 422
        assert refused.json()["detail"]["error"] == "hold_not_permitted"
        # …nor OVERWRITE it with a kind it may set, which would release it just as
        # surely as clearHold (final-review F1).
        refused = c.patch(f"/api/pm/work-items/{wid}/overlay",
                          json={"holdKind": "evidence", "holdReason": "correlate with #2"})
        assert refused.status_code == 422
        assert refused.json()["detail"]["error"] == "hold_not_permitted"
        still = c.patch(f"/api/pm/work-items/{wid}/overlay", json={},
                        headers=IDENTITY_HEADERS).json()
        assert still["holdKind"] == "owner_action"
        assert still["holdBy"] == "testuser@example.com"
        # a legacy value is no longer accepted anywhere
        legacy = c.patch(f"/api/pm/work-items/{wid}/overlay",
                         json={"triageState": "needs_human"}, headers=IDENTITY_HEADERS)
        assert legacy.status_code == 422


def test_reject_by_loopback_caller_records_agent_actor():
    """Rejecting is one of the two flows spec §8 authorises to write ``owner_action``
    regardless of actor class, so an agent-class rejection must SUCCEED —
    the Reject button has to work there — while recording the truth about who did it:
    ``hold_by == "lan@local"`` and ``actorClass == "agent"``, never a person's login
    (final-review F4)."""
    from server.db import db_session
    from sqlalchemy import select
    from server.db.models import AuditEvent, TriageProposal, WorkItem

    with _client() as c:
        c.headers.update(AGENT_HEADERS)
        _register(c, "Viberpit", repo="o/r")
        pid, wid = _seed_one_pending(c, feature_slug="sessions")
        r = c.post(f"/api/pm/triage/{pid}/reject")
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "rejected"

        async def _check():
            async with db_session() as db:
                prop = (await db.execute(select(TriageProposal).where(
                    TriageProposal.id == pid))).scalar_one()
                wi = (await db.execute(select(WorkItem).where(
                    WorkItem.id == wid))).scalar_one()
                detail = (await db.execute(select(AuditEvent.detail).where(
                    AuditEvent.type == "pm.hold.set"))).scalars().one()
                return prop.status, wi.hold_kind, wi.hold_by, wi.hold_set_at, detail
        status, hold_kind, hold_by, hold_set_at, detail = c.portal.call(_check)
        assert status == "rejected"
        assert hold_kind == "owner_action"
        assert hold_by == "lan@local"
        assert hold_set_at is not None
        assert detail["actorClass"] == "agent"


def test_overlay_hold_reason_without_hold_kind_is_bad_hold():
    """A bare holdReason with no holdKind names nothing to hold and must be
    rejected outright (#task-3 review finding 2), not silently ignored."""
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")
        r = c.patch(f"/api/pm/work-items/{wid}/overlay",
                    json={"holdReason": "x"}, headers=IDENTITY_HEADERS)
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["error"] == "bad_hold"


def test_overlay_clear_hold_on_unheld_item_is_a_true_no_op():
    """clearHold on an item with no hold must not stamp classified_by or fire the
    overlay audit — clear_hold no-ops internally, and the route must not treat
    that as an applied change (#task-3 review finding 2)."""
    from server.db import db_session
    from sqlalchemy import select
    from server.db.models import AuditEvent

    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")
        pre = c.patch(f"/api/pm/work-items/{wid}/overlay", json={},
                      headers=IDENTITY_HEADERS).json()
        assert pre["holdKind"] is None

        async def _count():
            async with db_session() as db:
                return len((await db.execute(select(AuditEvent).where(
                    AuditEvent.type == "pm.workitem.overlay"))).scalars().all())
        before = c.portal.call(_count)

        r = c.patch(f"/api/pm/work-items/{wid}/overlay", json={"clearHold": True},
                    headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        assert r.json()["classifiedBy"] == pre["classifiedBy"]
        assert r.json()["classifiedAt"] == pre["classifiedAt"]

        after = c.portal.call(_count)
        assert after == before


def test_work_item_outcomes_endpoint():
    """`GET /api/pm/work-items/{id}/outcomes` — every dispatch this issue has had,
    newest first, camelCase keys (spec §6/§7); a 404 shape for an unknown item."""
    from datetime import datetime, timezone

    from server.db import db_session
    from server.db.models import DispatchOutcome

    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")

        async def _seed_outcomes():
            async with db_session() as db:
                db.add(DispatchOutcome(
                    target_ref="o/r#1", outcome="no_pr", cause="tests_failed",
                    attempt_no=1, body_fingerprint="fp1",
                    created_at=datetime(2026, 9, 10, 12, 0, 0, tzinfo=timezone.utc)))
                db.add(DispatchOutcome(
                    target_ref="o/r#1", outcome="merged", pr_number=42,
                    attempt_no=2, body_fingerprint="fp1", first_pass_merge=True,
                    created_at=datetime(2026, 9, 10, 12, 5, 0, tzinfo=timezone.utc)))
        c.portal.call(_seed_outcomes)

        r = c.get(f"/api/pm/work-items/{wid}/outcomes", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        items = r.json()["items"]
        assert [i["outcome"] for i in items] == ["merged", "no_pr"]   # newest first
        assert items[0]["prNumber"] == 42
        assert items[0]["firstPassMerge"] is True
        assert items[0]["attemptNo"] == 2
        assert items[1]["cause"] == "tests_failed"
        assert items[1]["attemptNo"] == 1

        missing = c.get("/api/pm/work-items/nope/outcomes", headers=IDENTITY_HEADERS)
        assert missing.status_code == 404
        assert missing.json()["detail"]["error"] == "not_found"


def test_drift_accept_reproposes_orphaned_siblings():
    """Two no_fit items share a suggestion; the drift map merged a matching
    Feature. Accepting one links it AND re-proposes the sibling against the new
    feature as a fresh pending proposal (design §6.3)."""
    from sqlalchemy import select

    from server.db import db_session
    from server.db.models import Feature, Project, TriageProposal, WorkItem

    with _client() as c:
        _register(c, "Viberpit", repo="o/r")

        async def _seed():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                feat = Feature(project_id=p.id, slug="offline-mode",
                               title="Offline mode", state="live")
                db.add(feat)
                await db.flush()
                ids = []
                for n in (1, 2):
                    w = WorkItem(repo="o/r", number=n, kind="issue",
                                 title=f"#{n}", state="open",
                                 triage_state="unclassified")
                    db.add(w)
                    await db.flush()
                    tp = TriageProposal(work_item_id=w.id, status="pending",
                                        no_fit_suggestion="offline-mode",
                                        rationale="offline")
                    db.add(tp)
                    await db.flush()
                    ids.append((tp.id, w.id))
                return ids
        (pid1, wid1), (pid2, _wid2) = c.portal.call(_seed)

        r = c.post("/api/pm/triage/accept-bulk", json={"ids": [pid1]},
                   headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        assert r.json()["accepted"] == 1

        async def _check():
            async with db_session() as db:
                sib = (await db.execute(select(TriageProposal).where(
                    TriageProposal.id == pid2))).scalar_one()
                accepted_item = (await db.execute(select(WorkItem).where(
                    WorkItem.id == wid1))).scalar_one()
                return (sib.status, sib.proposed_feature_id,
                        sib.no_fit_suggestion, accepted_item.feature_id)
        status_, fid, no_fit, accepted_fid = c.portal.call(_check)
        # the sibling stays pending but now points at the newly-merged feature
        assert status_ == "pending"
        assert fid is not None
        assert no_fit is None
        # the accepted item itself was linked to the drift-resolved feature
        assert accepted_fid == fid


def test_accept_bulk_savepoint_covers_the_sibling_repropose():
    """Regression (#1495): the sibling re-propose is INSIDE each id's savepoint.

    It reads as if it might not be — the loop is not lexically next to the
    ``begin_nested()`` in ``accept_bulk``, it is two frames down inside
    ``apply_accept`` — and if it ever moves back out, a failure there would leave
    this id's accept committed against a half-re-pointed drift cluster: the work
    item classified, some siblings re-pointed with their ``no_fit_suggestion``
    destroyed, and no record that anything went wrong beyond one ``failed`` row.

    So this pins the property rather than the call graph: make the re-propose
    blow up, and this id must roll back WHOLE (item unclassified, proposal still
    pending, sibling untouched) while an unrelated id in the same batch still
    lands."""
    from sqlalchemy import select

    from server.db import db_session
    from server.db.models import Feature, Project, TriageProposal, WorkItem
    from server.pm import triage_accept

    with _client() as c:
        _register(c, "Viberpit", repo="o/r")

        async def _seed():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                # The drift shape: the suggested slug is now a REAL feature, so
                # accepting either no_fit proposal re-points the other.
                db.add(Feature(project_id=p.id, slug="offline-mode",
                               title="Offline mode", state="live"))
                await db.flush()
                ids = []
                for n in (1, 2):
                    w = WorkItem(repo="o/r", number=n, kind="issue",
                                 title=f"#{n}", state="open",
                                 triage_state="unclassified")
                    db.add(w)
                    await db.flush()
                    tp = TriageProposal(work_item_id=w.id, status="pending",
                                        no_fit_suggestion="offline-mode",
                                        rationale="offline")
                    db.add(tp)
                    await db.flush()
                    ids.append((tp.id, w.id))
                return ids
        (drift_pid, drift_wid), (sib_pid, sib_wid) = c.portal.call(_seed)
        # An id with nothing to do with the drift cluster: the batch must still
        # land it, or a rolled-back savepoint is indistinguishable from a
        # rolled-back request.
        good_pid, good_wid = _seed_one_pending(c, feature_slug="sessions", number=3)

        async def _boom(*_a, **_kw):
            raise RuntimeError("repropose exploded")

        # Patched on the OWNING module: `apply_accept` resolves the name there, so
        # that is the seam the call site under test actually goes through.
        with patch.object(triage_accept, "_repropose_siblings", _boom):
            r = c.post("/api/pm/triage/accept-bulk",
                       json={"ids": [drift_pid, good_pid]}, headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        body = r.json()
        by_id = {x["id"]: x for x in body["results"]}
        assert by_id[drift_pid] == {"id": drift_pid, "ok": False, "error": "failed"}
        assert by_id[good_pid] == {"id": good_pid, "ok": True}
        assert body["accepted"] == 1

        async def _check():
            async with db_session() as db:
                items = {w.id: w for w in (await db.execute(select(WorkItem).where(
                    WorkItem.id.in_([drift_wid, sib_wid, good_wid])))).scalars().all()}
                props = {p.id: p for p in (await db.execute(
                    select(TriageProposal).where(TriageProposal.id.in_(
                        [drift_pid, sib_pid, good_pid])))).scalars().all()}
                return items, props
        items, props = c.portal.call(_check)
        # The failing id rolled back WHOLE — including the overlay write and the
        # undo snapshot `apply_accept` had already made before the explosion.
        assert items[drift_wid].triage_state == "unclassified"
        assert items[drift_wid].feature_id is None
        assert props[drift_pid].status == "pending"
        assert props[drift_pid].undo_snapshot is None
        # …and its sibling keeps the classifier's original suggestion, which the
        # re-propose destroys irrecoverably when it succeeds.
        assert props[sib_pid].status == "pending"
        assert props[sib_pid].no_fit_suggestion == "offline-mode"
        assert props[sib_pid].proposed_feature_id is None
        # The unrelated id is committed, so this was a savepoint and not a
        # whole-session rollback.
        assert items[good_wid].triage_state == "classified"
        assert props[good_pid].status == "accepted"


def test_drift_accept_handles_two_siblings_in_one_batch():
    """Both halves of one drift cluster in the SAME ids list. Accepting the first
    re-points the second (clearing its no_fit_suggestion), so the second id must
    still accept cleanly against its freshly-set proposed_feature_id — the batch
    loop has to be re-entrant across its own side effects."""
    from sqlalchemy import select

    from server.db import db_session
    from server.db.models import Feature, Project, TriageProposal, WorkItem

    with _client() as c:
        _register(c, "Viberpit", repo="o/r")

        async def _seed():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                db.add(Feature(project_id=p.id, slug="offline-mode",
                               title="Offline mode", state="live"))
                await db.flush()
                ids = []
                for n in (1, 2):
                    w = WorkItem(repo="o/r", number=n, kind="issue",
                                 title=f"#{n}", state="open",
                                 triage_state="unclassified")
                    db.add(w)
                    await db.flush()
                    tp = TriageProposal(work_item_id=w.id, status="pending",
                                        no_fit_suggestion="offline-mode",
                                        rationale="offline")
                    db.add(tp)
                    await db.flush()
                    ids.append((tp.id, w.id))
                return ids
        (pid1, wid1), (pid2, wid2) = c.portal.call(_seed)

        r = c.post("/api/pm/triage/accept-bulk", json={"ids": [pid1, pid2]},
                   headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        assert r.json()["accepted"] == 2, r.text
        assert all(x["ok"] for x in r.json()["results"])

        async def _check():
            async with db_session() as db:
                items = (await db.execute(select(WorkItem).where(
                    WorkItem.id.in_([wid1, wid2])))).scalars().all()
                return {w.id: w.feature_id for w in items}
        by_id = c.portal.call(_check)
        assert by_id[wid1] is not None
        assert by_id[wid1] == by_id[wid2]


def test_drift_accept_via_single_accept_route():
    """The drift branch lives in the shared ``apply_accept`` helper, so plain
    single-accept inherits it: a no_fit whose suggestion is now a real feature
    links to that feature and re-proposes its siblings."""
    from sqlalchemy import select

    from server.db import db_session
    from server.db.models import Feature, Project, TriageProposal, WorkItem

    with _client() as c:
        _register(c, "Viberpit", repo="o/r")

        async def _seed():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                db.add(Feature(project_id=p.id, slug="offline-mode",
                               title="Offline mode", state="live"))
                await db.flush()
                ids = []
                for n in (1, 2):
                    w = WorkItem(repo="o/r", number=n, kind="issue",
                                 title=f"#{n}", state="open",
                                 triage_state="unclassified")
                    db.add(w)
                    await db.flush()
                    tp = TriageProposal(work_item_id=w.id, status="pending",
                                        no_fit_suggestion="offline-mode",
                                        rationale="offline")
                    db.add(tp)
                    await db.flush()
                    ids.append((tp.id, w.id))
                return ids
        (pid1, wid1), (pid2, _wid2) = c.portal.call(_seed)

        r = c.post(f"/api/pm/triage/{pid1}/accept", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text

        async def _check():
            async with db_session() as db:
                w = (await db.execute(select(WorkItem).where(
                    WorkItem.id == wid1))).scalar_one()
                sib = (await db.execute(select(TriageProposal).where(
                    TriageProposal.id == pid2))).scalar_one()
                return w.feature_id, sib.proposed_feature_id, sib.no_fit_suggestion
        fid, sib_fid, sib_no_fit = c.portal.call(_check)
        assert fid is not None
        assert sib_fid == fid
        assert sib_no_fit is None


def test_drift_accept_never_binds_another_projects_feature():
    """Regression: Feature.slug is unique only per project (uq_feature_slug), so
    the drift lookup MUST be scoped to the work item's OWN project. Alpha owns a
    Feature 'offline-mode'; a beta work item's drift accept must never bind to
    it, and beta's own pending sibling must be left alone."""
    from sqlalchemy import select

    from server.db import db_session
    from server.db.models import Feature, Project, TriageProposal, WorkItem

    with _client() as c:
        _register(c, "Alpha", repo="o/alpha")
        _register(c, "Beta", repo="o/beta")

        async def _seed():
            async with db_session() as db:
                alpha = (await db.execute(select(Project).where(
                    Project.slug == "alpha"))).scalar_one()
                feat = Feature(project_id=alpha.id, slug="offline-mode",
                               title="Offline mode", state="live")
                db.add(feat)
                await db.flush()
                out = {"alphaFeatureId": feat.id}
                for repo, n in (("o/beta", 1), ("o/beta", 2)):
                    w = WorkItem(repo=repo, number=n, kind="issue",
                                 title=f"#{n}", state="open",
                                 triage_state="unclassified")
                    db.add(w)
                    await db.flush()
                    tp = TriageProposal(work_item_id=w.id, status="pending",
                                        no_fit_suggestion="offline-mode",
                                        rationale="offline")
                    db.add(tp)
                    await db.flush()
                    out[f"p{n}"] = tp.id
                    out[f"w{n}"] = w.id
                return out
        seeded = c.portal.call(_seed)

        r = c.post("/api/pm/triage/accept-bulk",
                   json={"ids": [seeded["p1"]]}, headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text

        async def _check():
            async with db_session() as db:
                w = (await db.execute(select(WorkItem).where(
                    WorkItem.id == seeded["w1"]))).scalar_one()
                sib = (await db.execute(select(TriageProposal).where(
                    TriageProposal.id == seeded["p2"]))).scalar_one()
                return w.feature_id, sib.proposed_feature_id, sib.no_fit_suggestion
        fid, sib_fid, sib_no_fit = c.portal.call(_check)
        # NEVER alpha's feature — beta owns no matching feature, so no link at all.
        assert fid != seeded["alphaFeatureId"]
        assert fid is None
        # …and the cross-project sibling sweep must not have fired either.
        assert sib_fid != seeded["alphaFeatureId"]
        assert sib_no_fit == "offline-mode"


def test_accept_bulk_one_failure_does_not_roll_back_the_batch():
    """Regression: a non-HTTPException from one id used to escape the route, so
    get_db rolled the WHOLE session back — the already-flushed accepts of the
    earlier ids were reverted and the caller got a 500. Each id now runs in its
    own savepoint and the batch stays a 200 aggregate."""
    from sqlalchemy import select

    from server.api import pm as pm_api
    from server.db import db_session
    from server.db.models import TriageProposal, WorkItem

    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        pid1, wid1 = _seed_one_pending(c, feature_slug="sessions", number=1)
        pid2, wid2 = _seed_one_pending(c, feature_slug="queue", number=2)

        # Patched through the ROUTER's reference (the name the route body resolves),
        # not the owning module's, so the seam is the call site under test.
        real_apply = pm_api.apply_accept

        async def _flaky(db, proposal, *, decided_by, audit_identity, edits=None, ownership=None):
            # Mutate first, THEN blow up: proves the savepoint discards this id's
            # partial work while leaving the sibling ids' work committed.
            await real_apply(db, proposal, decided_by=decided_by,
                             audit_identity=audit_identity, edits=edits, ownership=ownership)
            if proposal.id == pid2:
                raise RuntimeError("boom")

        with patch.object(pm_api, "apply_accept", _flaky):
            r = c.post("/api/pm/triage/accept-bulk",
                       json={"ids": [pid1, pid2]}, headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["accepted"] == 1
        by_id = {x["id"]: x for x in body["results"]}
        assert by_id[pid1]["ok"] is True
        assert by_id[pid2] == {"id": pid2, "ok": False, "error": "failed"}

        async def _check():
            async with db_session() as db:
                items = {w.id: w for w in (await db.execute(select(WorkItem).where(
                    WorkItem.id.in_([wid1, wid2])))).scalars().all()}
                props = {p.id: p for p in (await db.execute(
                    select(TriageProposal).where(
                        TriageProposal.id.in_([pid1, pid2])))).scalars().all()}
                return ((items[wid1].triage_state, props[pid1].status),
                        (items[wid2].triage_state, props[pid2].status))
        first, second = c.portal.call(_check)
        assert first == ("classified", "accepted")      # survived the sibling's failure
        assert second == ("unclassified", "pending")    # rolled back to itself only


def test_reject_bulk_parks_every_id_and_reports_per_id():
    """reject-bulk runs the SAME park-with-owner-action-hold path as single-reject
    (one helper, not a second copy) and reports per-id outcomes in a 200
    aggregate — an unknown id and an already-decided id are that id's failure,
    never the batch's."""
    from sqlalchemy import select

    from server.db import db_session
    from server.db.models import AuditEvent, TriageProposal, WorkItem

    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        pid1, wid1 = _seed_one_pending(c, feature_slug="sessions", number=1)
        pid2, wid2 = _seed_one_pending(c, no_fit_suggestion="billing", number=2)

        r = c.post("/api/pm/triage/reject-bulk",
                   json={"ids": [pid1, pid2, "ghost"]}, headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["rejected"] == 2
        by_id = {x["id"]: x for x in body["results"]}
        assert by_id[pid1] == {"id": pid1, "ok": True}
        assert by_id[pid2] == {"id": pid2, "ok": True}
        assert by_id["ghost"] == {"id": "ghost", "ok": False, "error": "not_found"}

        # A second sweep over a decided id is `not_pending`, not a 409 or a 500.
        r2 = c.post("/api/pm/triage/reject-bulk", json={"ids": [pid1]},
                    headers=IDENTITY_HEADERS)
        assert r2.status_code == 200, r2.text
        assert r2.json()["rejected"] == 0
        assert r2.json()["results"] == [{"id": pid1, "ok": False, "error": "not_pending"}]

        # Both items carry the rejecting PERSON's owner-action hold, exactly as a
        # single reject leaves them — read back through the overlay read-through.
        for wid in (wid1, wid2):
            wi = c.patch(f"/api/pm/work-items/{wid}/overlay", json={},
                         headers=IDENTITY_HEADERS)
            assert wi.status_code == 200, wi.text
            assert wi.json()["holdKind"] == "owner_action"
            assert wi.json()["holdBy"] == "testuser@example.com"

        async def _check():
            async with db_session() as db:
                props = {p.id: p for p in (await db.execute(
                    select(TriageProposal).where(
                        TriageProposal.id.in_([pid1, pid2])))).scalars().all()}
                items = {w.id: w for w in (await db.execute(select(WorkItem).where(
                    WorkItem.id.in_([wid1, wid2])))).scalars().all()}
                sweep = (await db.execute(select(AuditEvent.detail).where(
                    AuditEvent.type == "pm.triage.reject_bulk"))).scalars().all()
                return props, items, sweep
        props, items, sweep = c.portal.call(_check)
        for pid, wid in ((pid1, wid1), (pid2, wid2)):
            assert props[pid].status == "rejected"
            assert props[pid].resolved_at is not None
            # The undo snapshot is taken, so the sweep's toast can take it back.
            assert props[pid].undo_snapshot is not None
            assert items[wid].hold_kind == "owner_action"
        # One sweep audit naming what landed vs what was asked for; the failed
        # second sweep landed nothing.
        assert [s["proposalIds"] for s in sweep] == [[pid1, pid2], []]
        assert sweep[0]["requestedIds"] == [pid1, pid2, "ghost"]
        assert sweep[0]["rejected"] == 2

        # …and both have left the pending queue.
        listed = c.get("/api/pm/triage", headers=IDENTITY_HEADERS)
        assert listed.status_code == 200
        assert [i["id"] for i in listed.json()] == []


def test_reject_bulk_one_failure_does_not_roll_back_the_batch():
    """The reject twin of the accept-bulk savepoint guard: one id blowing up
    mid-write is reported as that id's ``failed`` and its partial work is
    discarded, while the sibling id's rejection stays committed."""
    from sqlalchemy import select

    from server.api import pm as pm_api
    from server.db import db_session
    from server.db.models import TriageProposal, WorkItem

    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        pid1, wid1 = _seed_one_pending(c, feature_slug="sessions", number=1)
        pid2, wid2 = _seed_one_pending(c, feature_slug="queue", number=2)

        real_apply = pm_api.apply_reject

        async def _flaky(db, prop, **kw):
            # Mutate first, THEN blow up: the savepoint must discard this id's
            # hold and status flip while leaving the sibling's committed.
            await real_apply(db, prop, **kw)
            if prop.id == pid2:
                raise RuntimeError("boom")

        with patch.object(pm_api, "apply_reject", _flaky):
            r = c.post("/api/pm/triage/reject-bulk",
                       json={"ids": [pid1, pid2]}, headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["rejected"] == 1
        by_id = {x["id"]: x for x in body["results"]}
        assert by_id[pid1] == {"id": pid1, "ok": True}
        assert by_id[pid2] == {"id": pid2, "ok": False, "error": "failed"}

        async def _check():
            async with db_session() as db:
                items = {w.id: w for w in (await db.execute(select(WorkItem).where(
                    WorkItem.id.in_([wid1, wid2])))).scalars().all()}
                props = {p.id: p for p in (await db.execute(
                    select(TriageProposal).where(
                        TriageProposal.id.in_([pid1, pid2])))).scalars().all()}
                return ((items[wid1].hold_kind, props[pid1].status),
                        (items[wid2].hold_kind, props[pid2].status))
        first, second = c.portal.call(_check)
        assert first == ("owner_action", "rejected")   # survived the sibling's failure
        assert second == (None, "pending")             # rolled back to itself only


def _delete_work_item(c, work_item_id):
    """Drop the WorkItem row out from under a still-pending proposal.

    The real shape this stands in for: the GitHub reconciler deletes a work item
    (issue transferred, repo unmapped) between the proposal being written and a
    human deciding it. ``apply_accept`` then raises ``WorkItemMissing``, and both
    accept routes owe a specific answer rather than a 500."""
    from sqlalchemy import delete

    from server.db import db_session
    from server.db.models import WorkItem

    async def _run():
        async with db_session() as db:
            await db.execute(delete(WorkItem).where(WorkItem.id == work_item_id))
    c.portal.call(_run)


def test_accept_404s_when_the_work_item_row_is_gone():
    """``WorkItemMissing`` out of the shared ``apply_accept`` maps to a 404
    ``work_item_missing`` — not the 500 an unhandled LookupError would be, and
    not the generic ``not_found`` the proposal lookup answers (the proposal is
    right there; it is the item it names that vanished)."""
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        pid, wid = _seed_one_pending(c, feature_slug="sessions")
        _delete_work_item(c, wid)

        r = c.post(f"/api/pm/triage/{pid}/accept", headers=IDENTITY_HEADERS)
        assert r.status_code == 404, r.text
        assert r.json()["detail"] == {"error": "work_item_missing"}


def test_accept_bulk_reports_work_item_missing_per_id():
    """The per-id twin: one id's missing work item is that id's failure, with
    the SAME ``work_item_missing`` code single-accept 404s with — not the
    generic ``failed`` the catch-all branch would downgrade it to, and not a
    batch-wide error that would lose the ids that did land."""
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        gone_pid, gone_wid = _seed_one_pending(c, feature_slug="sessions", number=1)
        good_pid, good_wid = _seed_one_pending(c, feature_slug="queue", number=2)
        _delete_work_item(c, gone_wid)

        r = c.post("/api/pm/triage/accept-bulk",
                   json={"ids": [gone_pid, good_pid]}, headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["accepted"] == 1
        by_id = {x["id"]: x for x in body["results"]}
        assert by_id[gone_pid] == {"id": gone_pid, "ok": False,
                                   "error": "work_item_missing"}
        assert by_id[good_pid] == {"id": good_pid, "ok": True}

        # …and the savepoint left the good id's work committed.
        from sqlalchemy import select

        from server.db import db_session
        from server.db.models import TriageProposal, WorkItem

        async def _check():
            async with db_session() as db:
                w = (await db.execute(select(WorkItem).where(
                    WorkItem.id == good_wid))).scalar_one()
                props = {p.id: p.status for p in (await db.execute(
                    select(TriageProposal).where(TriageProposal.id.in_(
                        [gone_pid, good_pid])))).scalars().all()}
                return w.triage_state, props
        state, props = c.portal.call(_check)
        assert state == "classified"
        assert props[good_pid] == "accepted"
        assert props[gone_pid] == "pending"     # untouched, still decidable


def test_accept_rejects_out_of_range_rice_edits():
    """Accept-with-edits writes the same four numbers the overlay PATCH does, so
    it needs the same range guard.

    The inbox used to PATCH the overlay first and get this validation for free;
    it no longer does (the pre-accept PATCH corrupted the undo snapshot, which
    is taken from the overlay AS IT WAS before the decision). Without this the
    only thing standing between a typo and an inverted roadmap ordering was the
    browser.
    """
    from sqlalchemy import select

    from server.db import db_session
    from server.db.models import TriageProposal, WorkItem

    with _client() as c:
        _register(c, "viberpit", repo="o/r")
        pid, wid = _seed_one_pending(c, feature_slug="sessions")

        for edits in ({"effort": 0}, {"effort": -1}, {"reach": -1},
                      {"impact": 10001}, {"confidence": -5}, {"reach": "lots"}):
            bad = c.post(f"/api/pm/triage/{pid}/accept", json={"edits": edits},
                         headers=IDENTITY_HEADERS)
            assert bad.status_code == 422, (edits, bad.text)
            assert bad.json()["detail"]["error"] == "bad_rice_value"

        # Refused BEFORE anything was written: the proposal is still decidable.
        async def _check():
            async with db_session() as db:
                prop = (await db.execute(select(TriageProposal).where(
                    TriageProposal.id == pid))).scalar_one()
                wi = (await db.execute(select(WorkItem).where(
                    WorkItem.id == wid))).scalar_one()
                return prop.status, wi.triage_state
        assert c.portal.call(_check)[0] == "pending"

        ok = c.post(f"/api/pm/triage/{pid}/accept",
                    json={"edits": {"effort": 1, "reach": 0, "impact": 10000,
                                    "confidence": 0}},
                    headers=IDENTITY_HEADERS)
        assert ok.status_code == 200, ok.text


def test_accept_rejects_boolean_rice_edits():
    """`True` IS an `int` in Python, so a bare isinstance check waves it through
    and `effort: true` lands in the overlay as a 1 nobody typed — a real RICE
    score, silently invented from a JSON type error."""
    with _client() as c:
        _register(c, "viberpit", repo="o/r")
        pid, _wid = _seed_one_pending(c, feature_slug="sessions")
        for edits in ({"effort": True}, {"reach": False}, {"impact": True},
                      {"confidence": False}):
            bad = c.post(f"/api/pm/triage/{pid}/accept", json={"edits": edits},
                         headers=IDENTITY_HEADERS)
            assert bad.status_code == 422, (edits, bad.text)
            assert bad.json()["detail"]["error"] == "bad_rice_value"
            assert "whole number" in bad.json()["detail"]["message"]


def test_accept_with_edits_rejects_an_unknown_feature_id():
    """`featureId` in an accept body writes `WorkItem.feature_id` directly, the
    same column the overlay PATCH writes — and the PATCH 404s an id that names no
    row. Accept-with-edits replaced that PATCH, so it has to answer the same way;
    without this the item points at a feature that does not exist and every
    consumer keyed on feature→project reads a dangling id."""
    from sqlalchemy import select

    from server.db import db_session
    from server.db.models import TriageProposal, WorkItem

    with _client() as c:
        _register(c, "viberpit", repo="o/r")
        pid, wid = _seed_one_pending(c, feature_slug="sessions")

        bad = c.post(f"/api/pm/triage/{pid}/accept",
                     json={"edits": {"featureId": "f-does-not-exist"}},
                     headers=IDENTITY_HEADERS)
        assert bad.status_code == 404, bad.text
        assert bad.json()["detail"]["error"] == "feature_not_found"

        # Refused BEFORE anything was written: the proposal is still decidable.
        async def _check():
            async with db_session() as db:
                prop = (await db.execute(select(TriageProposal).where(
                    TriageProposal.id == pid))).scalar_one()
                wi = (await db.execute(select(WorkItem).where(
                    WorkItem.id == wid))).scalar_one()
                return prop.status, wi.triage_state, prop.proposed_feature_id
        status_, state, real_feature_id = c.portal.call(_check)
        assert (status_, state) == ("pending", "unclassified")

        # An id that DOES name a feature still accepts.
        ok = c.post(f"/api/pm/triage/{pid}/accept",
                    json={"edits": {"featureId": real_feature_id}},
                    headers=IDENTITY_HEADERS)
        assert ok.status_code == 200, ok.text

        # An explicit null is "no home", not a lookup — it must not 404.
        pid2, _wid2 = _seed_one_pending(c, number=91)
        ok2 = c.post(f"/api/pm/triage/{pid2}/accept",
                     json={"edits": {"featureId": None}}, headers=IDENTITY_HEADERS)
        assert ok2.status_code == 200, ok2.text


class _FakeMapChangesService:
    """Stands in for the real GitHub-backed ``MapChangesService`` (mirrors the
    ``pm_onboard_spawn_map``/``pm_classify_run`` stub pattern above): records a
    ``create`` op on ``edit()`` — 422'ing ``slug_taken`` exactly as the real
    service does when a ``Feature`` with that slug already exists — then
    materializes it into the ``Feature`` table on ``_resync_now()``, standing
    in for a real doc commit + index resync without touching GitHub."""

    def __init__(self):
        self._pending: list[tuple[str, object]] = []

    async def edit(self, db, project, op, identity):
        from sqlalchemy import select

        from server.db.models import Feature
        from server.pm.map_changes_ops import MapOpError
        existing = (await db.execute(select(Feature).where(
            Feature.project_id == project.id, Feature.slug == op.slug,
        ))).scalar_one_or_none()
        if op.op == "create" and existing is not None:
            raise MapOpError("slug_taken", f"'{op.slug}' already exists")
        self._pending.append((project.id, op))
        return None, None, None

    async def _resync_now(self, db, project):
        from server.db.models import Feature
        still_pending = []
        for project_id, op in self._pending:
            if project_id == project.id:
                db.add(Feature(project_id=project_id, slug=op.slug, title=op.title,
                               state="proposed"))
            else:
                still_pending.append((project_id, op))
        self._pending = still_pending
        await db.flush()


def test_accept_with_new_capability_creates_it_and_classifies_in_one_call():
    """`edits.newCapability` creates the capability on the product's
    map-changes branch, resyncs it into the ``Feature`` index synchronously,
    and classifies the work item onto it — all in the one accept call, so a
    triage reviewer never has to round-trip through the map-changes UI first."""
    from sqlalchemy import select

    from server.db import db_session
    from server.db.models import Feature, WorkItem

    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        c.app.state.orchestrator.pm_map_changes = _FakeMapChangesService  # type: ignore[method-assign]
        pid, wid = _seed_one_pending(c, repo="o/r")

        r = c.post(f"/api/pm/triage/{pid}/accept",
                   json={"edits": {"newCapability": {"title": "Payments", "slug": "payments"}}},
                   headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text

        async def _check():
            async with db_session() as db:
                feat = (await db.execute(select(Feature).where(
                    Feature.slug == "payments"))).scalar_one()
                wi = (await db.execute(select(WorkItem).where(
                    WorkItem.id == wid))).scalar_one()
                return feat, wi
        feat, wi = c.portal.call(_check)
        assert feat.title == "Payments"
        assert feat.state == "proposed"
        assert wi.feature_id == feat.id


def test_accept_rejects_both_feature_id_and_new_capability():
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        c.app.state.orchestrator.pm_map_changes = _FakeMapChangesService  # type: ignore[method-assign]
        pid, _wid = _seed_one_pending(c, feature_slug="sessions", repo="o/r")

        r = c.post(f"/api/pm/triage/{pid}/accept",
                   json={"edits": {"featureId": "some-id",
                                  "newCapability": {"title": "X", "slug": "x"}}},
                   headers=IDENTITY_HEADERS)
        assert r.status_code == 400, r.text
        assert r.json()["detail"]["error"] == "bad_edit"


def test_accept_new_capability_slug_collision_is_422():
    from server.db import db_session
    from server.db.models import Feature, Project
    from sqlalchemy import select

    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        c.app.state.orchestrator.pm_map_changes = _FakeMapChangesService  # type: ignore[method-assign]

        async def _seed_existing():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                db.add(Feature(project_id=p.id, slug="payments", title="Payments",
                               state="live"))
        c.portal.call(_seed_existing)

        pid, _wid = _seed_one_pending(c, repo="o/r")
        r = c.post(f"/api/pm/triage/{pid}/accept",
                   json={"edits": {"newCapability": {"title": "Payments", "slug": "payments"}}},
                   headers=IDENTITY_HEADERS)
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["error"] == "slug_taken"


def test_accept_new_capability_gh_write_error_is_502_not_500():
    """A GitHub write failure inside ``svc.edit()`` (e.g. the commit mutation
    itself fails) must translate through the same ``_map_changes_http`` every
    other map-changes route uses, not bubble up as an unhandled 500 — the
    except clause on the ``svc.edit``/``_resync_now`` call has to match the
    other three map-changes routes' tuple exactly, not just ``MapOpError``."""
    from server.pm.map_changes_gh import GhWriteError

    class _FailingMapChangesService:
        async def edit(self, db, project, op, identity):
            raise GhWriteError("commit", "boom")

        async def _resync_now(self, db, project):
            raise AssertionError("must not be reached: edit() already raised")

    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        c.app.state.orchestrator.pm_map_changes = _FailingMapChangesService  # type: ignore[method-assign]
        pid, _wid = _seed_one_pending(c, repo="o/r")

        r = c.post(f"/api/pm/triage/{pid}/accept",
                   json={"edits": {"newCapability": {"title": "Payments", "slug": "payments"}}},
                   headers=IDENTITY_HEADERS)
        assert r.status_code == 502, r.text
        assert r.json()["detail"]["error"] == "github"


def test_accept_new_capability_missing_slug_is_400_not_500():
    """A malformed ``newCapability`` (missing the ``slug`` key) must 400 as
    ``bad_edit`` — before this fix, ``new_capability["slug"]`` raised a bare
    ``KeyError`` out of the route as an unhandled 500."""
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        c.app.state.orchestrator.pm_map_changes = _FakeMapChangesService  # type: ignore[method-assign]
        pid, _wid = _seed_one_pending(c, repo="o/r")

        r = c.post(f"/api/pm/triage/{pid}/accept",
                   json={"edits": {"newCapability": {"title": "Payments"}}},
                   headers=IDENTITY_HEADERS)
        assert r.status_code == 400, r.text
        assert r.json()["detail"]["error"] == "bad_edit"


def test_accept_falsy_new_capability_is_400_not_a_silent_plain_accept():
    """A PRESENT but falsy ``newCapability`` (``{}``, ``null``, ``""``, ``0``)
    used to slip past the route's truthiness check and fall through to a plain
    accept onto the AI's own suggestion — a 200 saying the capability was
    created when nothing was. Presence, not truthiness, is the gate."""
    for value in ({}, None, "", 0, [], "payments"):
        with _client() as c:
            _register(c, "Viberpit", repo="o/r")
            c.app.state.orchestrator.pm_map_changes = _FakeMapChangesService  # type: ignore[method-assign]
            pid, _wid = _seed_one_pending(c, repo="o/r")

            r = c.post(f"/api/pm/triage/{pid}/accept",
                       json={"edits": {"newCapability": value}},
                       headers=IDENTITY_HEADERS)
            assert r.status_code == 400, f"{value!r} -> {r.status_code}: {r.text}"
            assert r.json()["detail"]["error"] == "bad_edit"


def test_accept_falsy_new_capability_with_feature_id_is_still_mutually_exclusive():
    """…and a falsy ``newCapability`` alongside ``featureId`` is refused as the
    mutually-exclusive pair it is, rather than quietly honouring the
    ``featureId`` leg."""
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        c.app.state.orchestrator.pm_map_changes = _FakeMapChangesService  # type: ignore[method-assign]
        pid, _wid = _seed_one_pending(c, feature_slug="sessions", repo="o/r")

        r = c.post(f"/api/pm/triage/{pid}/accept",
                   json={"edits": {"featureId": "some-id", "newCapability": {}}},
                   headers=IDENTITY_HEADERS)
        assert r.status_code == 400, r.text
        assert r.json()["detail"]["error"] == "bad_edit"
        assert "mutually exclusive" in r.json()["detail"]["message"]


def test_overlay_patch_rejects_out_of_range_rice_values():
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")

        for payload in ({"effort": 0}, {"effort": -1}, {"reach": -1},
                        {"impact": 10001}, {"confidence": -5}):
            bad = c.patch(f"/api/pm/work-items/{wid}/overlay", json=payload,
                          headers=IDENTITY_HEADERS)
            assert bad.status_code == 422, (payload, bad.text)
            assert bad.json()["detail"]["error"] == "bad_rice_value"

        ok = c.patch(f"/api/pm/work-items/{wid}/overlay",
                     json={"effort": 1, "reach": 0, "impact": 10000,
                           "confidence": 0}, headers=IDENTITY_HEADERS)
        assert ok.status_code == 200, ok.text


def test_overlay_patch_with_empty_body_is_a_no_op():
    """An empty PATCH must not flip an AI-classified item to human-classified:
    there was no human decision to record."""
    from sqlalchemy import select

    from server.db import db_session
    from server.db.models import AuditEvent, WorkItem

    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")

        async def _mark_ai():
            async with db_session() as db:
                w = (await db.execute(select(WorkItem).where(
                    WorkItem.id == wid))).scalar_one()
                w.classified_by = "ai"
                w.classified_at = None
        c.portal.call(_mark_ai)

        r = c.patch(f"/api/pm/work-items/{wid}/overlay", json={},
                    headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        assert r.json()["classifiedBy"] == "ai"
        assert r.json()["classifiedAt"] is None

        async def _check():
            async with db_session() as db:
                w = (await db.execute(select(WorkItem).where(
                    WorkItem.id == wid))).scalar_one()
                audits = (await db.execute(select(AuditEvent).where(
                    AuditEvent.type == "pm.workitem.overlay"))).scalars().all()
                return w.classified_by, w.classified_at, len(audits)
        by, at, n_audit = c.portal.call(_check)
        assert (by, at, n_audit) == ("ai", None, 0)


def test_triage_rows_carry_project_slug():
    """The inbox header groups by project, so every row resolves its project
    server-side via ProjectRepo.repo → Project.slug (the client must not guess)."""
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        _seed_one_pending(c, feature_slug="sessions", repo="o/r", number=1)
        # an item whose repo belongs to no project → projectSlug is null
        _seed_one_pending(c, feature_slug=None, repo="other/unowned", number=7)

        rows = c.get("/api/pm/triage", headers=IDENTITY_HEADERS)
        assert rows.status_code == 200, rows.text
        by_repo = {row["repo"]: row for row in rows.json()}
        assert by_repo["o/r"]["projectSlug"] == "viberpit"
        assert by_repo["other/unowned"]["projectSlug"] is None

        # the projectSlug filter still narrows the list
        filtered = c.get("/api/pm/triage?projectSlug=viberpit",
                         headers=IDENTITY_HEADERS)
        assert filtered.status_code == 200
        assert [row["repo"] for row in filtered.json()] == ["o/r"]


def test_onboarding_view_carries_the_map_pr_search_link():
    """The wizard's await-map-PR step needs somewhere to send the user. The PR
    number is not stored, but the branch is deterministic, so the view carries
    a GitHub PR search on that branch for the primary repo."""
    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")
        r = c.get("/api/pm/projects/viberpit/onboarding", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        map_pr = r.json()["mapPr"]
        assert map_pr["branch"] == "pm/feature-map-viberpit"
        assert map_pr["url"] == (
            "https://github.com/o/r/pulls?q=is%3Apr+head%3Apm%2Ffeature-map-viberpit")


def test_advance_live_transitions_state():
    """advance-live: 200 from map_merged or classifying → live; 409 otherwise."""
    from server.db import db_session
    from sqlalchemy import select
    from server.db.models import Project

    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")

        r = c.post("/api/pm/projects/viberpit/advance-live", headers=IDENTITY_HEADERS)
        assert r.status_code == 409
        assert r.json()["detail"]["error"] == "not_classifying"

        async def _set(state):
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                p.onboarding_state = state
        assert c.portal is not None
        c.portal.call(_set, "classifying")

        r = c.post("/api/pm/projects/viberpit/advance-live", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        assert r.json()["onboardingState"] == "live"

        async def _check():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                assert p.onboarding_state == "live"
        c.portal.call(_check)

        # live is absorbing: a second tap is a 409, not a silent no-op
        r = c.post("/api/pm/projects/viberpit/advance-live", headers=IDENTITY_HEADERS)
        assert r.status_code == 409


@pytest.mark.parametrize("stored, expected", [
    (None, {"dispatch": "auto"}),
    ({"max_in_flight": 2}, {"max_in_flight": 2, "dispatch": "auto"}),
    ({"dispatch": "off"}, {"dispatch": "off"}),
    ({"dispatch": "propose"}, {"dispatch": "propose"}),
])
def test_advance_live_seeds_dispatch_only_when_absent(stored, expected):
    """Reaching ``live`` writes the product's policy through ``seed_live_dispatch``
    (automation-jobs spec §7): an unset ``dispatch`` becomes ``auto``; a stored one —
    even ``off`` — is the owner's choice and survives. A seed bumps the policy
    revision, so an editor open on the old one refreshes rather than overwrites."""
    from server.db import db_session
    from sqlalchemy import select
    from server.db.models import Project

    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")

        async def _prime():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                p.onboarding_state = "classifying"
                p.automation_policy = stored
                return p.automation_policy_updated_at
        assert c.portal is not None
        revision = c.portal.call(_prime)

        r = c.post("/api/pm/projects/viberpit/advance-live", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text

        async def _read():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                return p.onboarding_state, p.automation_policy, p.automation_policy_updated_at
        state, policy, after = c.portal.call(_read)
        assert state == "live"
        assert policy == expected
        assert (after != revision) is (policy != stored)


def test_advance_live_seed_patches_only_dispatch_and_is_audited(monkeypatch):
    """The seed patches ``dispatch`` alone: a stored BARE trusted author is never
    re-bound, so going live makes no GitHub lookup — here one that would fail — and
    still lands ``dispatch: auto``. The seed is one system ``pm.project.policy`` audit."""
    from server.db import db_session
    from sqlalchemy import select
    from server.db.models import AuditEvent, Project
    from server.pm import github_identity

    async def _lookup_fails(login):
        raise RuntimeError("GitHub is down")
    monkeypatch.setattr(github_identity, "resolve_github_user_id", _lookup_fails)

    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")

        async def _prime():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                p.onboarding_state = "classifying"
                p.automation_policy = {"trusted_authors": ["someone"]}
        assert c.portal is not None
        c.portal.call(_prime)

        r = c.post("/api/pm/projects/viberpit/advance-live", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text

        async def _read():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                audits = (await db.execute(select(AuditEvent).where(
                    AuditEvent.type == "pm.project.policy"))).scalars().all()
                return p.onboarding_state, p.automation_policy, [
                    (a.identity, a.detail) for a in audits]
        state, policy, audits = c.portal.call(_read)
        assert state == "live"
        assert policy == {"trusted_authors": ["someone"], "dispatch": "auto"}
        assert len(audits) == 1
        identity, detail = audits[0]
        assert identity == "system"
        assert detail["slug"] == "viberpit" and detail["reason"] == "onboarding_live"
        assert detail["changes"]["dispatch"] == {"before": "off", "after": "auto"}


def test_triage_undo_restores_overlay_and_pending():
    """Controller ruling: the seed's starting triageState is 'unclassified', not
    the literal 'proposed' — read the pre-accept overlay and assert undo restores
    exactly THOSE values, rather than hardcoding a state the seed never sets."""
    with _client() as c:
        _register(c, "viberpit", repo="o/r")
        pid, wid = _seed_one_pending(c, feature_slug="sessions")
        pre = c.patch(f"/api/pm/work-items/{wid}/overlay", json={},
                      headers=IDENTITY_HEADERS).json()
        r = c.post(f"/api/pm/triage/{pid}/accept", json={"edits": {"impact": 9}},
                   headers=IDENTITY_HEADERS)
        assert r.status_code == 200
        async def mark_map_resolved():
            from server.db import db_session
            from server.db.models import TriageProposal
            async with db_session() as db:
                proposal = await db.get(TriageProposal, pid)
                proposal.map_resolution = {"source": "observed"}
        c.portal.call(mark_map_resolved)
        r = c.post(f"/api/pm/triage/{pid}/undo", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        async def assert_resolution_cleared():
            from server.db import db_session
            from server.db.models import TriageProposal
            async with db_session() as db:
                assert (await db.get(TriageProposal, pid)).map_resolution is None
        c.portal.call(assert_resolution_cleared)
        assert r.json() == {"id": pid, "status": "pending", "workItemId": wid,
                            "triageState": pre["triageState"]}
        # the proposal is pending again and listed
        assert any(p["id"] == pid for p in c.get("/api/pm/triage", headers=IDENTITY_HEADERS).json())
        # the overlay is back to its pre-accept values
        r = c.patch(f"/api/pm/work-items/{wid}/overlay", json={}, headers=IDENTITY_HEADERS)
        body = r.json()
        assert body["triageState"] == pre["triageState"]
        assert body["impact"] == pre["impact"] and body["featureId"] == pre["featureId"]
        assert body["classifiedBy"] == pre["classifiedBy"]
        assert body["classifiedAt"] == pre["classifiedAt"]
        # a second undo is refused: it is pending, not resolved
        assert c.post(f"/api/pm/triage/{pid}/undo", headers=IDENTITY_HEADERS).status_code == 409
        assert c.post(f"/api/pm/triage/{pid}/undo",
                      headers=IDENTITY_HEADERS).json()["detail"]["error"] == "not_resolved"
        # and it can be accepted again
        assert c.post(f"/api/pm/triage/{pid}/accept", headers=IDENTITY_HEADERS).status_code == 200


def test_triage_undo_after_reject():
    """Same controller ruling as above: assert undo restores the pre-reject
    overlay values (whatever the seed set them to), not a hardcoded literal."""
    with _client() as c:
        _register(c, "viberpit", repo="o/r")
        pid, wid = _seed_one_pending(c, feature_slug="sessions")
        pre = c.patch(f"/api/pm/work-items/{wid}/overlay", json={},
                      headers=IDENTITY_HEADERS).json()
        assert c.post(f"/api/pm/triage/{pid}/reject", headers=IDENTITY_HEADERS).status_code == 200
        rejected = c.patch(f"/api/pm/work-items/{wid}/overlay", json={},
                           headers=IDENTITY_HEADERS).json()
        # reject no longer moves triage_state to the removed needs_human value —
        # it parks the item with an owner-action hold instead (spec 2026-09-18 §3).
        assert rejected["triageState"] == pre["triageState"]
        assert rejected["holdKind"] == "owner_action"
        r = c.post(f"/api/pm/triage/{pid}/undo", headers=IDENTITY_HEADERS)
        assert r.status_code == 200
        assert r.json()["triageState"] == pre["triageState"]
        after = c.patch(f"/api/pm/work-items/{wid}/overlay", json={},
                        headers=IDENTITY_HEADERS).json()
        assert after["triageState"] == pre["triageState"]
        assert after["impact"] == pre["impact"] and after["featureId"] == pre["featureId"]
        assert after["classifiedBy"] == pre["classifiedBy"]
        assert after["classifiedAt"] == pre["classifiedAt"]
        assert after["holdKind"] == pre["holdKind"]


def test_triage_undo_unknown_and_expired(monkeypatch):
    import server.api.pm as pm_api
    with _client() as c:
        _register(c, "viberpit", repo="o/r")
        assert c.post("/api/pm/triage/nope/undo", headers=IDENTITY_HEADERS).status_code == 404
        pid, _ = _seed_one_pending(c, feature_slug="sessions")
        assert c.post(f"/api/pm/triage/{pid}/accept", headers=IDENTITY_HEADERS).status_code == 200
        monkeypatch.setattr(pm_api, "TRIAGE_UNDO_WINDOW_S", 0)
        r = c.post(f"/api/pm/triage/{pid}/undo", headers=IDENTITY_HEADERS)
        assert r.status_code == 409
        assert r.json()["detail"]["error"] == "undo_expired"


def test_triage_undo_writes_audit_row():
    """No GET /api/audit route exists — read the row the DB-side way, following
    the idiom in test_overlay_patch_with_empty_body_is_a_no_op."""
    from sqlalchemy import select

    from server.db import db_session
    from server.db.models import AuditEvent

    with _client() as c:
        _register(c, "viberpit", repo="o/r")
        pid, wid = _seed_one_pending(c, feature_slug="sessions")
        assert c.post(f"/api/pm/triage/{pid}/accept", headers=IDENTITY_HEADERS).status_code == 200
        assert c.post(f"/api/pm/triage/{pid}/undo", headers=IDENTITY_HEADERS).status_code == 200

        async def _check():
            async with db_session() as db:
                return (await db.execute(select(AuditEvent).where(
                    AuditEvent.type == "pm.triage.undo"))).scalars().all()
        found = c.portal.call(_check)
        assert len(found) == 1
        assert found[0].detail["proposalId"] == pid and found[0].detail["workItemId"] == wid
        assert found[0].detail["previousStatus"] == "accepted"


def test_triage_undo_restores_classified_at_across_naive_sqlite_roundtrip():
    """Fix-round-1 regression: on SQLite a DateTime(timezone=True) column hands
    back a NAIVE datetime after a round trip through the DB — the exact slip the
    DB clock rule exists for. Pre-set classified_at directly (simulating a prior
    classification), accept (forcing apply_accept to re-query the WorkItem fresh
    off SQLite, which comes back naive), undo, and assert the restored
    classifiedAt is the SAME INSTANT as what was set — compared as parsed aware
    datetimes, not strings, so a silent naive/aware drift would fail the
    comparison rather than being masked by string formatting."""
    from datetime import datetime, timezone

    from sqlalchemy import select

    from server.db import db_session
    from server.db.models import WorkItem

    prior_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

    with _client() as c:
        _register(c, "viberpit", repo="o/r")
        pid, wid = _seed_one_pending(c, feature_slug="sessions")

        async def _preset():
            async with db_session() as db:
                w = (await db.execute(select(WorkItem).where(
                    WorkItem.id == wid))).scalar_one()
                w.classified_by = "ai"
                w.classified_at = prior_at
        c.portal.call(_preset)

        assert c.post(f"/api/pm/triage/{pid}/accept",
                      headers=IDENTITY_HEADERS).status_code == 200
        assert c.post(f"/api/pm/triage/{pid}/undo",
                      headers=IDENTITY_HEADERS).status_code == 200

        body = c.patch(f"/api/pm/work-items/{wid}/overlay", json={},
                       headers=IDENTITY_HEADERS).json()
        assert body["classifiedBy"] == "ai"
        restored = datetime.fromisoformat(body["classifiedAt"])
        # Deliberately NOT coerced here: a server-side naive/aware slip must fail
        # this assertion, not be silently healed by the test.
        assert restored.tzinfo is not None, (
            f"classifiedAt round-tripped without a UTC offset ({body['classifiedAt']!r}) "
            "— naive/aware slip")
        assert restored == prior_at


def test_triage_undo_no_snapshot_409():
    """A row resolved before undo_snapshot existed (or otherwise cleared) answers
    409 no_snapshot rather than restoring garbage. Null the column through the
    app's own DB session after a real accept, mirroring _seed_one_pending's
    c.portal.call idiom."""
    from sqlalchemy import select

    from server.db import db_session
    from server.db.models import TriageProposal

    with _client() as c:
        _register(c, "viberpit", repo="o/r")
        pid, _wid = _seed_one_pending(c, feature_slug="sessions")
        assert c.post(f"/api/pm/triage/{pid}/accept",
                      headers=IDENTITY_HEADERS).status_code == 200

        async def _clear_snapshot():
            async with db_session() as db:
                prop = (await db.execute(select(TriageProposal).where(
                    TriageProposal.id == pid))).scalar_one()
                prop.undo_snapshot = None
        c.portal.call(_clear_snapshot)

        r = c.post(f"/api/pm/triage/{pid}/undo", headers=IDENTITY_HEADERS)
        assert r.status_code == 409
        assert r.json()["detail"]["error"] == "no_snapshot"


def test_triage_undo_no_snapshot_beats_the_window(monkeypatch):
    """The case the no_snapshot branch actually EXISTS for: a row decided before
    the column was added. Such a row is also, always, outside the undo window —
    so with the window checked first it could only ever have answered
    undo_expired, and no_snapshot documented a reachable-by-nobody state. The
    missing snapshot is the more specific reason; it is the one reported."""
    import server.api.pm as pm_api
    from sqlalchemy import select

    from server.db import db_session
    from server.db.models import TriageProposal

    with _client() as c:
        _register(c, "viberpit", repo="o/r")
        pid, _wid = _seed_one_pending(c, feature_slug="sessions")
        assert c.post(f"/api/pm/triage/{pid}/accept",
                      headers=IDENTITY_HEADERS).status_code == 200

        async def _clear_snapshot():
            async with db_session() as db:
                prop = (await db.execute(select(TriageProposal).where(
                    TriageProposal.id == pid))).scalar_one()
                prop.undo_snapshot = None
        c.portal.call(_clear_snapshot)
        # Aged out as well — the pre-migration row's real shape.
        monkeypatch.setattr(pm_api, "TRIAGE_UNDO_WINDOW_S", 0)

        r = c.post(f"/api/pm/triage/{pid}/undo", headers=IDENTITY_HEADERS)
        assert r.status_code == 409
        assert r.json()["detail"]["error"] == "no_snapshot", r.text


def test_undo_of_an_auto_accept_marks_the_proposal_auto_undone():
    """Spec §8: a human undid the machine once; the machine never gets a second
    vote. Undo restores the overlay exactly as for a human accept AND flags the
    proposal."""
    from sqlalchemy import select
    from server.db import db_session
    from server.db.models import Feature, Project, TriageProposal, WorkItem
    from server.pm.triage_accept import apply_accept

    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")

        async def _seed():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                f = Feature(project_id=p.id, slug="sessions", title="Sessions", state="live")
                w = WorkItem(repo="o/r", number=1, kind="issue", title="a",
                             state="open", triage_state="proposed")
                db.add_all([f, w])
                await db.flush()
                prop = TriageProposal(work_item_id=w.id, proposed_feature_id=f.id,
                                      confidence_level="high", status="pending")
                db.add(prop)
                await db.flush()
                await apply_accept(db, prop, decided_by="auto", audit_identity="pm-triage", ownership=await ownership_snapshot(db, "o/r"))
                return prop.id
        pid = c.portal.call(_seed)

        r = c.post(f"/api/pm/triage/{pid}/undo", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text

        async def _check():
            async with db_session() as db:
                prop = (await db.execute(select(TriageProposal).where(
                    TriageProposal.id == pid))).scalar_one()
                w = (await db.execute(select(WorkItem).where(WorkItem.number == 1))).scalar_one()
                assert prop.status == "pending" and prop.auto_undone is True
                assert w.triage_state == "proposed" and w.classified_by is None
        c.portal.call(_check)


def test_undo_of_an_auto_accept_a_human_patched_first_still_marks_auto_undone():
    """`auto_undone` must come from the PROPOSAL's own record of who decided it,
    not from ``WorkItem.classified_by`` — that column is live overlay state any
    overlay PATCH rewrites to the caller's actor identity. Score the auto-accepted item inside the
    undo window (the exact thing the chip invites: look, tweak, then undo) and
    the machine's own decision is no longer legible from the work item. Read that
    way, the flag stayed NULL and the loop was free to auto-accept the same
    proposal on its next tick — undoing the human."""
    from sqlalchemy import select
    from server.db import db_session
    from server.db.models import Feature, Project, TriageProposal, WorkItem
    from server.pm.triage_accept import apply_accept

    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")

        async def _seed():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                f = Feature(project_id=p.id, slug="sessions", title="Sessions", state="live")
                w = WorkItem(repo="o/r", number=1, kind="issue", title="a",
                             state="open", triage_state="proposed")
                db.add_all([f, w])
                await db.flush()
                prop = TriageProposal(work_item_id=w.id, proposed_feature_id=f.id,
                                      confidence_level="high", status="pending")
                db.add(prop)
                await db.flush()
                await apply_accept(db, prop, decided_by="auto", audit_identity="pm-triage", ownership=await ownership_snapshot(db, "o/r"))
                return prop.id, w.id
        pid, wid = c.portal.call(_seed)

        patched = c.patch(f"/api/pm/work-items/{wid}/overlay", json={"reach": 5},
                          headers=IDENTITY_HEADERS)
        assert patched.status_code == 200, patched.text
        assert patched.json()["classifiedBy"] == "testuser@example.com"

        async def _snapshot():
            async with db_session() as db:
                return (await db.execute(select(TriageProposal.undo_snapshot).where(
                    TriageProposal.id == pid))).scalars().one()
        snap = c.portal.call(_snapshot)
        # `decidedBy` is the machine's decision, beside the snapshot rather than
        # inside it: `classifiedBy` is the PRE-accept overlay value (nobody had
        # classified the item), which is exactly why it cannot carry provenance.
        assert snap["decidedBy"] == "auto"
        assert snap["classifiedBy"] is None

        r = c.post(f"/api/pm/triage/{pid}/undo", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text

        async def _check():
            async with db_session() as db:
                prop = (await db.execute(select(TriageProposal).where(
                    TriageProposal.id == pid))).scalar_one()
                assert prop.status == "pending" and prop.auto_undone is True
        c.portal.call(_check)


def test_undo_of_a_human_accept_does_not_mark_auto_undone():
    """Mirror of the auto case: undoing a human decision must not flip the flag
    the loop checks — otherwise it would wrongly withhold the machine from a
    proposal it never touched."""
    from sqlalchemy import select
    from server.db import db_session
    from server.db.models import Feature, Project, TriageProposal, WorkItem
    from server.pm.triage_accept import apply_accept

    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")

        async def _seed():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                f = Feature(project_id=p.id, slug="sessions", title="Sessions", state="live")
                w = WorkItem(repo="o/r", number=1, kind="issue", title="a",
                             state="open", triage_state="proposed")
                db.add_all([f, w])
                await db.flush()
                prop = TriageProposal(work_item_id=w.id, proposed_feature_id=f.id,
                                      confidence_level="high", status="pending")
                db.add(prop)
                await db.flush()
                await apply_accept(db, prop, decided_by="human", audit_identity="tester", ownership=await ownership_snapshot(db, "o/r"))
                return prop.id
        pid = c.portal.call(_seed)

        r = c.post(f"/api/pm/triage/{pid}/undo", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text

        async def _check():
            async with db_session() as db:
                prop = (await db.execute(select(TriageProposal).where(
                    TriageProposal.id == pid))).scalar_one()
                assert prop.status == "pending" and prop.auto_undone is None
        c.portal.call(_check)


def test_triage_list_includes_a_fresh_auto_accept_with_its_marker():
    """The inbox chip (spec §8/§9) has nothing to render unless the list carries
    the auto-accepted row for the undo window."""
    from sqlalchemy import select
    from server.db import db_session
    from server.db.models import Feature, Project, TriageProposal, WorkItem
    from server.pm.triage_accept import apply_accept

    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")

        async def _seed():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                f = Feature(project_id=p.id, slug="sessions", title="Sessions", state="live")
                w_pending = WorkItem(repo="o/r", number=1, kind="issue", title="pending",
                                     state="open", triage_state="proposed")
                w_auto = WorkItem(repo="o/r", number=2, kind="issue", title="auto",
                                  state="open", triage_state="proposed")
                w_human = WorkItem(repo="o/r", number=3, kind="issue", title="human",
                                   state="open", triage_state="proposed")
                db.add_all([f, w_pending, w_auto, w_human])
                await db.flush()
                pending = TriageProposal(work_item_id=w_pending.id, proposed_feature_id=f.id,
                                         confidence_level="high", status="pending")
                auto_prop = TriageProposal(work_item_id=w_auto.id, proposed_feature_id=f.id,
                                           confidence_level="high", status="pending")
                human_prop = TriageProposal(work_item_id=w_human.id, proposed_feature_id=f.id,
                                            confidence_level="high", status="pending")
                db.add_all([pending, auto_prop, human_prop])
                await db.flush()
                await apply_accept(db, auto_prop, decided_by="auto", audit_identity="pm-triage", ownership=await ownership_snapshot(db, "o/r"))
                await apply_accept(db, human_prop, decided_by="human", audit_identity="tester", ownership=await ownership_snapshot(db, "o/r"))
                return pending.id, auto_prop.id, human_prop.id
        pending_id, auto_id, human_id = c.portal.call(_seed)

        r = c.get("/api/pm/triage", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        by_id = {row["id"]: row for row in r.json()}
        assert set(by_id) == {pending_id, auto_id}
        assert human_id not in by_id
        assert by_id[pending_id]["status"] == "pending"
        assert by_id[pending_id]["classifiedBy"] is None
        assert by_id[auto_id]["status"] == "accepted"
        assert by_id[auto_id]["classifiedBy"] == "auto"
        assert isinstance(by_id[auto_id]["resolvedAt"], str) and by_id[auto_id]["resolvedAt"]


def test_triage_list_pending_only_omits_a_fresh_auto_accept():
    """``?pendingOnly=true`` is the un-widened list — exactly ``status ==
    "pending"``. Consumers that COUNT the queue (the assistant's list_triage, and
    any caller that wants "awaiting a decision") must not see the undo-window
    rows the inbox renders, or they over-count by every fresh auto-accept."""
    from sqlalchemy import select
    from server.db import db_session
    from server.db.models import Feature, Project, TriageProposal, WorkItem
    from server.pm.triage_accept import apply_accept

    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")

        async def _seed():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                f = Feature(project_id=p.id, slug="sessions", title="Sessions", state="live")
                w_pending = WorkItem(repo="o/r", number=1, kind="issue", title="pending",
                                     state="open", triage_state="proposed")
                w_auto = WorkItem(repo="o/r", number=2, kind="issue", title="auto",
                                  state="open", triage_state="proposed")
                db.add_all([f, w_pending, w_auto])
                await db.flush()
                pending = TriageProposal(work_item_id=w_pending.id, proposed_feature_id=f.id,
                                         confidence_level="high", status="pending")
                auto_prop = TriageProposal(work_item_id=w_auto.id, proposed_feature_id=f.id,
                                           confidence_level="high", status="pending")
                db.add_all([pending, auto_prop])
                await db.flush()
                await apply_accept(db, auto_prop, decided_by="auto", audit_identity="pm-triage", ownership=await ownership_snapshot(db, "o/r"))
                return pending.id, auto_prop.id
        pending_id, auto_id = c.portal.call(_seed)

        widened = c.get("/api/pm/triage", headers=IDENTITY_HEADERS)
        assert {row["id"] for row in widened.json()} == {pending_id, auto_id}

        r = c.get("/api/pm/triage?pendingOnly=true", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        assert [row["id"] for row in r.json()] == [pending_id]


def test_triage_list_drops_an_auto_accept_after_the_undo_window():
    """Once past TRIAGE_UNDO_WINDOW_S, the row leaves the inbox — the same
    boundary undo_triage enforces to reject the undo POST itself."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import select
    from server.db import db_session
    from server.db.models import Feature, Project, TriageProposal, WorkItem
    from server.pm.triage_accept import apply_accept

    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")

        async def _seed():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                f = Feature(project_id=p.id, slug="sessions", title="Sessions", state="live")
                w = WorkItem(repo="o/r", number=1, kind="issue", title="a",
                             state="open", triage_state="proposed")
                db.add_all([f, w])
                await db.flush()
                prop = TriageProposal(work_item_id=w.id, proposed_feature_id=f.id,
                                      confidence_level="high", status="pending")
                db.add(prop)
                await db.flush()
                await apply_accept(db, prop, decided_by="auto", audit_identity="pm-triage", ownership=await ownership_snapshot(db, "o/r"))
                return prop.id
        pid = c.portal.call(_seed)

        import server.api.pm as pm_api

        async def _age_out():
            async with db_session() as db:
                prop = (await db.execute(select(TriageProposal).where(
                    TriageProposal.id == pid))).scalar_one()
                prop.resolved_at = (datetime.now(timezone.utc)
                                    - timedelta(seconds=pm_api.TRIAGE_UNDO_WINDOW_S + 5))
        c.portal.call(_age_out)

        r = c.get("/api/pm/triage", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        assert all(row["id"] != pid for row in r.json())


def test_triage_list_keeps_an_auto_accept_a_human_patched_inside_the_window():
    """The inbox chip's row must not vanish when a human scores the leaf inside
    the undo window: the overlay PATCH re-stamps ``WorkItem.classified_by`` as
    human, so the list's provenance is read off the proposal's own snapshot."""
    from sqlalchemy import select
    from server.db import db_session
    from server.db.models import Feature, Project, TriageProposal, WorkItem
    from server.pm.triage_accept import DECIDED_BY_AUTO, apply_accept

    with _client_with_stubbed_seams() as c:
        _register(c, "Viberpit", repo="o/r")

        async def _seed():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(
                    Project.slug == "viberpit"))).scalar_one()
                f = Feature(project_id=p.id, slug="sessions", title="Sessions", state="live")
                w = WorkItem(repo="o/r", number=1, kind="issue", title="a",
                             state="open", triage_state="proposed")
                db.add_all([f, w])
                await db.flush()
                prop = TriageProposal(work_item_id=w.id, proposed_feature_id=f.id,
                                      confidence_level="high", status="pending")
                db.add(prop)
                await db.flush()
                await apply_accept(db, prop, decided_by=DECIDED_BY_AUTO,
                                   audit_identity="pm-triage", ownership=await ownership_snapshot(db, "o/r"))
                return prop.id, w.id
        pid, wid = c.portal.call(_seed)

        r = c.patch(f"/api/pm/work-items/{wid}/overlay", json={"reach": 5},
                    headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text

        rows = c.get("/api/pm/triage", headers=IDENTITY_HEADERS).json()
        mine = [x for x in rows if x["id"] == pid]
        assert len(mine) == 1
        assert mine[0]["status"] == "accepted" and mine[0]["classifiedBy"] == "auto"


def test_ambiguous_accept_is_conflict_and_bulk_gathers_once(monkeypatch):
    from unittest.mock import AsyncMock
    from server.automations import target_identity
    from server.db import db_session
    from server.db.models import WorkItem, TriageProposal

    with _client_with_stubbed_seams() as c:
        _register(c, "First", repo="o/r")
        _register(c, "Second", repo="old/r")
        pid, wid = _seed_one_pending(c, feature_slug="sessions", number=1, project_slug="first")
        resolve = AsyncMock(return_value={"o/r": "o/r", "old/r": "o/r"})
        monkeypatch.setattr(target_identity, "resolve_repositories", resolve)
        response = c.post(f"/api/pm/triage/{pid}/accept", headers=IDENTITY_HEADERS)
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["ownershipState"] == "ambiguous"
        resolve.reset_mock()
        response = c.post("/api/pm/triage/accept-bulk", json={"ids": [pid, pid]}, headers=IDENTITY_HEADERS)
        assert response.status_code == 200, response.text
        assert response.json()["accepted"] == 0
        assert all(row["ownershipState"] == "ambiguous" for row in response.json()["results"])
        resolve.assert_awaited_once()

        async def unchanged():
            async with db_session() as db:
                assert (await db.get(TriageProposal, pid)).status == "pending"
                assert (await db.get(WorkItem, wid)).triage_state == "unclassified"
        c.portal.call(unchanged)


def test_policy_patch_requires_explicit_policy_and_refuses_stale_reset_edits():
    with _client() as c:
        c.post("/api/pm/projects", json={"name": "P", "slug": "p", "repos": [{"repo": "owner/repo"}]}, headers=IDENTITY_HEADERS)
        url = "/api/pm/projects/p/policy"
        assert c.patch(url, json={}, headers=IDENTITY_HEADERS).status_code == 422
        first = c.patch(url, json={"policy": {"dispatch": "off"}, "expectedUpdatedAt": None}, headers=IDENTITY_HEADERS)
        assert first.status_code == 200, first.text
        rev = first.json()["automationPolicyUpdatedAt"]
        assert rev
        assert c.patch(url, json={"policy": {"max_in_flight": 4}, "expectedUpdatedAt": None}, headers=IDENTITY_HEADERS).status_code == 409
        merged = c.patch(url, json={"policy": {"max_in_flight": 4}, "expectedUpdatedAt": rev}, headers=IDENTITY_HEADERS)
        assert merged.status_code == 200, merged.text
        assert merged.json()["automationPolicy"] == {"dispatch": "off", "max_in_flight": 4}
        reset = c.patch(url, json={"policy": None, "expectedUpdatedAt": merged.json()["automationPolicyUpdatedAt"]}, headers=IDENTITY_HEADERS)
        assert reset.status_code == 200, reset.text
        assert reset.json()["automationPolicy"] is None
        assert reset.json()["automationPolicyUpdatedAt"] != merged.json()["automationPolicyUpdatedAt"]
        assert c.patch(url, json={"policy": {"dispatch": "auto"}, "expectedUpdatedAt": rev}, headers=IDENTITY_HEADERS).status_code == 409
        # Compatibility callers merge sparsely, never erase unspecified choices.
        c.patch(url, json={"policy": {"dispatch": "off"}}, headers=IDENTITY_HEADERS)
        final = c.patch(url, json={"policy": {"max_in_flight": 2}}, headers=IDENTITY_HEADERS)
        assert final.json()["automationPolicy"] == {"dispatch": "off", "max_in_flight": 2}


def test_policy_patch_refuses_corrupt_stored_policy_but_allows_explicit_reset():
    from sqlalchemy import select
    from server.db import db_session
    from server.db.models import AuditEvent, Project
    with _client() as c:
        async def seed():
            async with db_session() as db:
                db.add(Project(name="Bad", slug="bad", automation_policy={"unknown_grant": True}))
        c.portal.call(seed)
        url = "/api/pm/projects/bad/policy"
        response = c.patch(url, json={"policy": {"max_in_flight": 2}}, headers=IDENTITY_HEADERS)
        assert response.status_code == 422, response.text
        async def observed():
            async with db_session() as db:
                p = (await db.scalars(select(Project).where(Project.slug == "bad"))).one()
                audits = (await db.scalars(select(AuditEvent).where(AuditEvent.type == "pm.project.policy"))).all()
                return p.automation_policy, p.automation_policy_updated_at, len(audits)
        assert c.portal.call(observed) == ({"unknown_grant": True}, None, 0)
        response = c.patch(url, json={"policy": None, "expectedUpdatedAt": None}, headers=IDENTITY_HEADERS)
        assert response.status_code == 200, response.text
        assert response.json()["automationPolicy"] is None
        assert response.json()["automationPolicyUpdatedAt"]
        assert c.portal.call(observed)[2] == 1


def test_policy_patch_expected_values_guard_the_confirmed_before():
    """`expected` (the assistant's update_product_policy) pins the values the confirmation
    card showed as "before": a mismatch is a 409 naming each field, and nothing is
    written; a match writes, and the audit row records before → after per field."""
    from sqlalchemy import select

    from server.db import db_session
    from server.db.models import AuditEvent

    with _client() as c:
        c.post("/api/pm/projects", json={"name": "P", "slug": "p",
                                         "repos": [{"repo": "owner/repo"}]},
               headers=IDENTITY_HEADERS)
        url = "/api/pm/projects/p/policy"
        assert c.patch(url, json={"policy": {"max_in_flight": 3}},
                       headers=IDENTITY_HEADERS).status_code == 200

        # The product detail carries the effective (default-filled) policy, which is
        # where the card's "before" values are read from.
        eff = c.get("/api/pm/projects/p", headers=IDENTITY_HEADERS).json()["effectivePolicy"]
        assert eff["max_in_flight"] == 3 and eff["risk_tolerance"] == "cautious"

        stale = c.patch(url, json={"policy": {"max_in_flight": 5, "risk_tolerance": "bold"},
                                   "expected": {"max_in_flight": 2,
                                                "risk_tolerance": "cautious"}},
                        headers=IDENTITY_HEADERS)
        assert stale.status_code == 409, stale.text
        detail = stale.json()["detail"]
        assert detail["error"] == "policy_expectation_mismatch"
        assert detail["mismatches"] == {"max_in_flight": {"expected": 2, "actual": 3}}
        assert "max_in_flight" in detail["message"]
        assert c.get("/api/pm/projects/p", headers=IDENTITY_HEADERS).json()[
            "automationPolicy"] == {"max_in_flight": 3}

        # An unknown field in `expected` is a 422, never a silently ignored guard.
        bad = c.patch(url, json={"policy": {"max_in_flight": 5},
                                 "expected": {"max_inflight": 3}}, headers=IDENTITY_HEADERS)
        assert bad.status_code == 422 and bad.json()["detail"]["error"] == "bad_policy"

        ok = c.patch(url, json={"policy": {"max_in_flight": 5, "skip_labels": ["on-hold"]},
                                "expected": {"max_in_flight": 3, "skip_labels": []}},
                     headers=IDENTITY_HEADERS)
        assert ok.status_code == 200, ok.text
        assert ok.json()["automationPolicy"] == {"max_in_flight": 5, "skip_labels": ["on-hold"]}
        assert ok.json()["effectivePolicy"]["max_in_flight"] == 5

        async def _audits():
            async with db_session() as db:
                return (await db.execute(select(AuditEvent).where(
                    AuditEvent.type == "pm.project.policy"))).scalars().all()
        last = c.portal.call(_audits)[-1]
        assert last.detail["changes"] == {
            "max_in_flight": {"before": 3, "after": 5},
            "skip_labels": {"before": [], "after": ["on-hold"]},
        }
        assert last.detail["expected"] == {"max_in_flight": 3, "skip_labels": []}
        assert last.detail["policy"] == {"max_in_flight": 5, "skip_labels": ["on-hold"]}


def test_triage_rows_carry_guidance_from_the_products_dispatch_policy():
    from sqlalchemy import select
    from server.db import db_session
    from server.db.models import Feature, Project, TriageProposal, WorkItem

    with _client() as c:
        _register(c, "Viberpit", repo="o/r")

        async def _seed():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(Project.slug == "viberpit"))).scalar_one()
                p.automation_policy = {"dispatch": "auto", "queue_min_status": "Ready"}
                f = Feature(project_id=p.id, slug="sessions", title="Sessions", state="live")
                w = WorkItem(repo="o/r", number=1, kind="issue", title="a", state="open",
                             triage_state="proposed")
                db.add_all([f, w])
                await db.flush()
                db.add(TriageProposal(work_item_id=w.id, proposed_feature_id=f.id,
                                      reach=3, impact=2, effort=1, confidence=2,
                                      rationale="fits", confidence_level="high", status="pending"))
        c.portal.call(_seed)

        row = c.get("/api/pm/triage", headers=IDENTITY_HEADERS).json()[0]
        g = row["guidance"]
        assert g["accept"]["immediate"][0]["text"] == "Files it under sessions with score 12; it leaves the inbox."
        assert g["accept"]["then"][0]["spawnsSession"] is True
        assert "coding session" in g["accept"]["then"][0]["text"]
        assert g["reject"]["when"] == "now"


def test_triage_guidance_for_an_unowned_repo_reads_as_dispatch_off():
    """No product owns the repo → defaults → nothing is dispatched."""
    from server.db import db_session
    from server.db.models import TriageProposal, WorkItem

    with _client() as c:
        async def _seed():
            async with db_session() as db:
                w = WorkItem(repo="nobody/owns", number=1, kind="issue", title="a", state="open",
                             triage_state="proposed")
                db.add(w)
                await db.flush()
                db.add(TriageProposal(work_item_id=w.id, no_fit_suggestion="billing",
                                      rationale="no fit", confidence_level="low", status="pending"))
        c.portal.call(_seed)
        row = c.get("/api/pm/triage", headers=IDENTITY_HEADERS).json()[0]
        assert row["guidance"]["accept"]["immediate"][0]["text"].startswith("Files it with no capability")
        assert "Dispatch is off" in row["guidance"]["accept"]["then"][0]["text"]


def test_hold_release_endpoint_is_the_retry_signal():
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")
        r = c.patch(f"/api/pm/work-items/{wid}/overlay",
                    json={"holdKind": "owner_action", "holdReason": "owner only"},
                    headers=IDENTITY_HEADERS)
        assert r.status_code == 200
        r = c.post(f"/api/pm/work-items/{wid}/hold/release", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        assert r.json()["released"] == "owner_action"
        assert r.json()["item"]["holdKind"] is None
        # idempotent no-op
        again = c.post(f"/api/pm/work-items/{wid}/hold/release", headers=IDENTITY_HEADERS)
        assert again.status_code == 200 and again.json()["released"] is None
        missing = c.post("/api/pm/work-items/nope/hold/release", headers=IDENTITY_HEADERS)
        assert missing.status_code == 404
        from server.db import db_session
        from sqlalchemy import select
        from server.db.models import AuditEvent

        async def _rows():
            async with db_session() as db:
                return [(e.detail, e.via) for e in (await db.execute(
                    select(AuditEvent).where(AuditEvent.type == "pm.hold.release"))).scalars().all()]
        rows = c.portal.call(_rows)
        assert [d["signal"] for d, _ in rows] == ["retry"] and rows[0][0]["actorClass"] == "person"
        assert rows[0][1] == "api"   # same shape as the overlay's release (F5)


def test_hold_release_refuses_a_decision_hold():
    """Spec §8: a decision hold resolves through its proposal, never through the
    Retry signal — Retry would drop the question on the floor and re-queue the item
    with the decision still unmade."""
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")
        # The hold comes from a PROPOSAL — the overlay may not set the kind at all
        # (spec §8), so this is the only way to get an item into the state.
        assert c.post(f"/api/pm/work-items/{wid}/decisions", json={
            "options": [{"key": "sqlite", "label": "SQLite"},
                        {"key": "pg", "label": "Postgres"}],
            "recommended_key": "pg", "rationale": "which storage engine?",
        }, headers=IDENTITY_HEADERS).status_code == 201
        r = c.post(f"/api/pm/work-items/{wid}/hold/release", headers=IDENTITY_HEADERS)
        assert r.status_code == 422 and r.json()["detail"]["error"] == "bad_hold"
        assert "proposal" in r.json()["detail"]["message"]
        from server.db import db_session
        from server.db.models import WorkItem

        async def _kind():
            async with db_session() as db:
                return (await db.get(WorkItem, wid)).hold_kind
        assert c.portal.call(_kind) == "decision"


def test_hold_release_refused_for_agent_class_caller():
    with _client() as c:
        c.headers.update(AGENT_HEADERS)
        _register(c, "Viberpit", repo="o/r")
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")
        c.patch(f"/api/pm/work-items/{wid}/overlay",
                json={"holdKind": "owner_action", "holdReason": "owner only"},
                headers=IDENTITY_HEADERS)
        r = c.post(f"/api/pm/work-items/{wid}/hold/release")   # AGENT_HEADERS: lan@local
        assert r.status_code == 422 and r.json()["detail"]["error"] == "hold_not_permitted"


def test_reconcile_save_releases_hold_on_human_board_edit():
    """The reconciler's project-items save runs THE release rule (spec §7)."""
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")
        c.patch(f"/api/pm/work-items/{wid}/overlay",
                json={"holdKind": "owner_action", "holdReason": "owner only"},
                headers=IDENTITY_HEADERS)
        from server.db import db_session
        from sqlalchemy import select
        from server.db.models import GhProject, GhProjectItem, Project, WorkItem
        from server.pm.gh_projects import GhProjectItemView

        async def _seed_board():
            async with db_session() as db:
                p = (await db.execute(select(Project).where(Project.slug == "viberpit"))).scalar_one()
                gh = GhProject(project_id=p.id, gh_node_id="PVT_1", gh_project_number=1, title="b")
                db.add(gh)
                await db.flush()
                db.add(GhProjectItem(gh_project_id=gh.id, work_item_id=wid,
                                     gh_item_node_id="PVTI_1", status="Held"))
                return gh.id
        gh_id = c.portal.call(_seed_board)
        orch = c.app.state.orchestrator
        view = GhProjectItemView(item_node_id="PVTI_1", repo="o/r", number=1, kind="issue",
                                 status="Ready", score=None, stage=None, updated_at=None)
        edits = c.portal.call(lambda: orch._pm_sync_save_project_items(gh_id, [view]))
        assert [(e.field, e.new) for e in edits] == [("Status", "Ready")]

        async def _item():
            async with db_session() as db:
                return (await db.execute(select(WorkItem).where(WorkItem.id == wid))).scalar_one().hold_kind
        assert c.portal.call(_item) is None


def test_issue_detail_carries_hold_fields_and_guidance():
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")
        r = c.get(f"/api/pm/work-items/{wid}/issue", headers=IDENTITY_HEADERS)
        assert r.status_code == 200
        assert r.json()["holdKind"] is None and r.json()["guidance"] is None
        c.patch(f"/api/pm/work-items/{wid}/overlay",
                json={"holdKind": "owner_action", "holdReason": "needs the owner's keyring"},
                headers=IDENTITY_HEADERS)
        r = c.get(f"/api/pm/work-items/{wid}/issue", headers=IDENTITY_HEADERS)
        body = r.json()
        assert body["holdKind"] == "owner_action" and body["holdReason"] == "needs the owner's keyring"
        assert body["holdBy"] == "testuser@example.com" and body["holdSetAt"]
        assert set(body["guidance"]) == {"retry", "implement"}
        assert body["ref"] == "o/r#1"
        # the hold is not part of the optimistic-concurrency version
        assert body["version"] == c.get(f"/api/pm/work-items/{wid}/issue", headers=IDENTITY_HEADERS).json()["version"]


def test_issue_detail_skips_the_policy_load_only_when_unheld():
    """`hold_guidance` decides which kinds carry copy; the endpoint just supplies a
    policy for whichever kind is on the row. owner_action's `implement` AND
    evidence's `investigate` (#1963's Investigate-now tap) both vary with the
    owning product's dispatch policy, so both now pay for the owning-product
    lookup / policy load — only the common unheld-issue case (no guidance is
    computed at all) pays for neither."""
    from unittest.mock import AsyncMock
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")
        loader = AsyncMock(name="load_policies", return_value={})
        with patch("server.api.pm.load_policies", loader):
            r = c.get(f"/api/pm/work-items/{wid}/issue", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        assert r.json()["guidance"] is None
        loader.assert_not_awaited()

        c.patch(f"/api/pm/work-items/{wid}/overlay",
                json={"holdKind": "evidence", "holdReason": "needs a repro"},
                headers=IDENTITY_HEADERS)
        loader2 = AsyncMock(name="load_policies", return_value={})
        with patch("server.api.pm.load_policies", loader2):
            r = c.get(f"/api/pm/work-items/{wid}/issue", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        assert r.json()["holdKind"] == "evidence"
        assert set(r.json()["guidance"]) == {"evidence", "investigate"}
        loader2.assert_awaited()


def test_issue_detail_guidance_for_evidence_and_none_for_stronger_model():
    """spec 2026-09-18 §5 + #1963: an evidence hold's live detail response carries
    the button-less `evidence` consequence AND the Investigate-now tap's own
    `investigate` consequence (the API gap task 6's own review caught —
    `guidance` must not stay null in production for this kind); `stronger_model`,
    which `hold_guidance` does not know, still reads as no guidance at all."""
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")
        c.patch(f"/api/pm/work-items/{wid}/overlay",
                json={"holdKind": "evidence", "holdReason": "auto-filed error report"},
                headers=IDENTITY_HEADERS)
        r = c.get(f"/api/pm/work-items/{wid}/issue", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["holdKind"] == "evidence"
        assert set(body["guidance"]) == {"evidence", "investigate"}
        e = body["guidance"]["evidence"]
        assert e["available"] is True
        assert "investigates this report instead of implementing it" in e["then"][0]["text"]
        assert e["immediate"] == []
        i = body["guidance"]["investigate"]
        assert i["when"] == "now"

        c.patch(f"/api/pm/work-items/{wid}/overlay",
                json={"holdKind": "stronger_model", "holdReason": "bounced at sonnet"},
                headers=IDENTITY_HEADERS)
        r = c.get(f"/api/pm/work-items/{wid}/issue", headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        assert r.json()["holdKind"] == "stronger_model" and r.json()["guidance"] is None


def _hold_for_escalation(c, wid, reason="bounced at opus; fable needs approval"):
    r = c.patch(f"/api/pm/work-items/{wid}/overlay",
                json={"holdKind": "owner_action", "holdReason": reason},
                headers=IDENTITY_HEADERS)
    assert r.status_code == 200, r.text
    return r.json()


def test_approve_escalation_releases_the_hold_dispatches_pinned_and_approves():
    """The Roadmap's "Approve escalation to fable" (an owner_action hold the runner
    wrote at an approval-clamped top): the hold ends with signal ``escalation``, the
    issue is dispatched NOW pinned to the approved tier, and the session the gate
    parks is approved by THIS person through the same path the Sessions page uses."""
    from unittest.mock import AsyncMock
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")
        held = _hold_for_escalation(c, wid)
        assert held["holdKind"] == "owner_action"
        detail = c.get(f"/api/pm/work-items/{wid}/issue", headers=IDENTITY_HEADERS).json()
        assert detail["escalation"] == {"bouncedAt": "opus", "needsApproval": "fable"}
        orch = c.app.state.sessions
        orch.backlog_runner_dispatch = AsyncMock(return_value={
            "status": "spawned", "session_id": "s-9", "session_name": "backlog o/r#1"})
        orch.resolve_model_approval = AsyncMock(return_value=None)
        r = c.post(f"/api/pm/work-items/{wid}/hold/approve-escalation",
                   json={"model": "Fable"}, headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "spawned" and body["session_id"] == "s-9"
        assert body["approval"] == "approved" and body["model"] == "fable"
        assert body["item"]["holdKind"] is None
        orch.backlog_runner_dispatch.assert_awaited_once_with(["o/r#1"], model="fable")
        orch.resolve_model_approval.assert_awaited_once_with(
            "s-9", "approve", identity="testuser@example.com")
        after = c.get(f"/api/pm/work-items/{wid}/issue", headers=IDENTITY_HEADERS).json()
        assert after["holdKind"] is None and after["escalation"] is None

        from sqlalchemy import select
        from server.db import db_session
        from server.db.models import AuditEvent

        async def _rows():
            async with db_session() as db:
                return [(e.type, e.detail) for e in (await db.execute(select(AuditEvent).where(
                    AuditEvent.type.in_(["pm.hold.release", "pm.hold.escalation_approved"])
                ))).scalars().all()]
        rows = c.portal.call(_rows)
        kinds = {t: d for t, d in rows}
        assert kinds["pm.hold.release"]["signal"] == "escalation"
        assert kinds["pm.hold.escalation_approved"] == {
            "workItemId": wid, "model": "fable", "requested": "fable", "bouncedAt": "opus"}


def test_approve_escalation_reports_an_already_allowed_tier_and_a_stuck_approval():
    """``resolve_model_approval`` raising ValueError means the gate did not park the
    session (the tier is allowed now) — not an error. Any other failure leaves the
    session parked for the Sessions page, reported as ``pending`` rather than 500."""
    from unittest.mock import AsyncMock
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")
        orch = c.app.state.sessions
        orch.backlog_runner_dispatch = AsyncMock(return_value={
            "status": "spawned", "session_id": "s-1", "session_name": None})
        _hold_for_escalation(c, wid)
        orch.resolve_model_approval = AsyncMock(side_effect=ValueError("no pending"))
        r = c.post(f"/api/pm/work-items/{wid}/hold/approve-escalation",
                   json={"model": "fable"}, headers=IDENTITY_HEADERS)
        assert r.status_code == 200 and r.json()["approval"] == "not_needed"
        _hold_for_escalation(c, wid)
        orch.resolve_model_approval = AsyncMock(side_effect=KeyError("s-1"))
        r = c.post(f"/api/pm/work-items/{wid}/hold/approve-escalation",
                   json={"model": "fable"}, headers=IDENTITY_HEADERS)
        assert r.status_code == 200 and r.json()["approval"] == "pending"
        # A refused dispatch never reaches the approval step; the hold is still
        # released (Implement now's documented order), and the status says why.
        _hold_for_escalation(c, wid)
        orch.backlog_runner_dispatch = AsyncMock(return_value={
            "status": "no_account", "session_id": None, "session_name": None})
        orch.resolve_model_approval = AsyncMock()
        r = c.post(f"/api/pm/work-items/{wid}/hold/approve-escalation",
                   json={"model": "fable"}, headers=IDENTITY_HEADERS)
        assert r.status_code == 200 and r.json()["status"] == "no_account"
        orch.resolve_model_approval.assert_not_awaited()
        assert r.json()["item"]["holdKind"] is None


def test_approve_escalation_refuses_what_is_not_an_escalation(monkeypatch):
    from unittest.mock import AsyncMock
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")
        orch = c.app.state.sessions
        orch.backlog_runner_dispatch = AsyncMock()
        # Unheld, and a plain owner_action hold: Retry is the tap, not approval.
        r = c.post(f"/api/pm/work-items/{wid}/hold/approve-escalation",
                   json={"model": "fable"}, headers=IDENTITY_HEADERS)
        assert r.status_code == 422 and r.json()["detail"]["error"] == "bad_hold"
        _hold_for_escalation(c, wid, reason="needs the keyring")
        r = c.post(f"/api/pm/work-items/{wid}/hold/approve-escalation",
                   json={"model": "fable"}, headers=IDENTITY_HEADERS)
        assert r.status_code == 422 and r.json()["detail"]["error"] == "bad_hold"
        # A real escalation, but not a ladder tier / a blocked tier.
        _hold_for_escalation(c, wid)
        r = c.post(f"/api/pm/work-items/{wid}/hold/approve-escalation",
                   json={"model": "gpt-9"}, headers=IDENTITY_HEADERS)
        assert r.status_code == 422 and r.json()["detail"]["error"] == "bad_model"

        async def blocked(db, *, model, account=None):
            return "block"
        monkeypatch.setattr("server.sessions.model_policy.resolve_model_policy", blocked)
        r = c.post(f"/api/pm/work-items/{wid}/hold/approve-escalation",
                   json={"model": "fable"}, headers=IDENTITY_HEADERS)
        assert r.status_code == 409 and r.json()["detail"]["error"] == "model_blocked"
        # Nothing was released or dispatched by any refusal.
        detail = c.get(f"/api/pm/work-items/{wid}/issue", headers=IDENTITY_HEADERS).json()
        assert detail["holdKind"] == "owner_action"
        orch.backlog_runner_dispatch.assert_not_awaited()
        missing = c.post("/api/pm/work-items/nope/hold/approve-escalation",
                         json={"model": "fable"}, headers=IDENTITY_HEADERS)
        assert missing.status_code == 404


def test_approve_escalation_refuses_an_issue_the_products_policy_skips():
    """cairnea/KinDash#16652: a hand-off hold the runner wrote before the product
    listed the issue's label in ``skip_labels`` is not an escalation anyone should
    approve — the queue would skip the issue as ``bot`` the moment the hold ended,
    so dispatching it is exactly what the policy forbids. Refused before anything
    changes: the hold stays, nothing is dispatched."""
    from unittest.mock import AsyncMock
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        r = c.patch("/api/pm/projects/viberpit/policy",
                    json={"policy": {"skip_labels": ["forced-deploy-audit"]}},
                    headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")

        from sqlalchemy import select
        from server.db import db_session
        from server.db.models import WorkItem

        async def _label():
            async with db_session() as db:
                w = (await db.execute(select(WorkItem).where(WorkItem.id == wid))).scalar_one()
                w.labels = ["ci-infrastructure", "forced-deploy-audit"]
                w.author = "app/github-actions"
        c.portal.call(_label)
        _hold_for_escalation(c, wid)
        orch = c.app.state.sessions
        orch.backlog_runner_dispatch = AsyncMock()
        r = c.post(f"/api/pm/work-items/{wid}/hold/approve-escalation",
                   json={"model": "fable"}, headers=IDENTITY_HEADERS)
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["error"] == "skipped_by_policy"
        assert "forced-deploy-audit" in r.json()["detail"]["message"]
        orch.backlog_runner_dispatch.assert_not_awaited()
        detail = c.get(f"/api/pm/work-items/{wid}/issue", headers=IDENTITY_HEADERS).json()
        assert detail["holdKind"] == "owner_action"
        # Drop the label from the policy and the same tap goes through — for a
        # product that works its trackers, since ``forced-deploy-audit`` is a
        # built-in tracker label (#2683).
        r = c.patch("/api/pm/projects/viberpit/policy",
                    json={"policy": {"skip_labels": [], "skip_self_closing_trackers": False}},
                    headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        orch.backlog_runner_dispatch = AsyncMock(return_value={
            "status": "spawned", "session_id": "s-1", "session_name": None})
        orch.resolve_model_approval = AsyncMock(return_value=None)
        r = c.post(f"/api/pm/work-items/{wid}/hold/approve-escalation",
                   json={"model": "fable"}, headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        orch.backlog_runner_dispatch.assert_awaited_once_with(["o/r#1"], model="fable")


def test_approve_escalation_refuses_an_env_windows_issue_while_the_vm_is_busy(monkeypatch):
    """The tap dispatches without re-ranking, so it must hold the queue's
    ``platform_busy`` line itself: a second live session on the one Windows VM is
    what design call 1 forbids. Free VM: the same tap goes through."""
    from unittest.mock import AsyncMock
    # A platform is only reachable through automation host routing (conftest turns
    # it off for every test).
    monkeypatch.setenv("VIBERPIT_AUTOMATION_HOST_ROUTING_ENABLED", "true")
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")

        from sqlalchemy import select
        from server.db import db_session
        from server.db.models import Host, Session, WorkItem

        async def _setup():
            async with db_session() as db:
                w = (await db.execute(select(WorkItem).where(WorkItem.id == wid))).scalar_one()
                w.labels = ["env: windows"]
                w.author = "app/github-actions"
                db.add(Host(name="w", endpoint="https://w:9443", enabled=True, healthy=True,
                            weight=100, platforms=["windows"]))
                db.add(Session(id="busy", name="busy", account_name="a", cwd="/tmp",
                               host="w", platform="windows", status="in_progress"))
        c.portal.call(_setup)
        _hold_for_escalation(c, wid)
        orch = c.app.state.sessions
        orch.backlog_runner_dispatch = AsyncMock(return_value={
            "status": "spawned", "session_id": "s-1", "session_name": None})
        orch.resolve_model_approval = AsyncMock(return_value=None)
        r = c.post(f"/api/pm/work-items/{wid}/hold/approve-escalation",
                   json={"model": "fable"}, headers=IDENTITY_HEADERS)
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["error"] == "platform_busy"
        orch.backlog_runner_dispatch.assert_not_awaited()

        async def _free():
            async with db_session() as db:
                row = (await db.execute(select(Session).where(Session.id == "busy"))).scalar_one()
                row.status = "handed_back"
        c.portal.call(_free)
        r = c.post(f"/api/pm/work-items/{wid}/hold/approve-escalation",
                   json={"model": "fable"}, headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        orch.backlog_runner_dispatch.assert_awaited_once_with(["o/r#1"], model="fable")


def test_approve_escalation_refuses_a_self_closing_tracker_unless_the_product_works_them():
    """#2683: a ``[flaky]`` tracker is skipped by the queue as ``tracker`` by default,
    so approving its escalation would dispatch what the policy says is not work. A
    product that opted back in (``skip_self_closing_trackers: false``) may approve."""
    from unittest.mock import AsyncMock
    with _client() as c:
        _register(c, "Viberpit", repo="o/r")
        _pid, wid = _seed_one_pending(c, feature_slug="sessions")

        from sqlalchemy import select
        from server.db import db_session
        from server.db.models import WorkItem

        async def _label():
            async with db_session() as db:
                w = (await db.execute(select(WorkItem).where(WorkItem.id == wid))).scalar_one()
                w.labels = ["flaky"]
                w.title = "[flaky] tasks/kanban-board.spec.ts › Escape (fp:102b4b8a)"
                w.author = "app/github-actions"
        c.portal.call(_label)
        _hold_for_escalation(c, wid)
        orch = c.app.state.sessions
        orch.backlog_runner_dispatch = AsyncMock()
        r = c.post(f"/api/pm/work-items/{wid}/hold/approve-escalation",
                   json={"model": "fable"}, headers=IDENTITY_HEADERS)
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["error"] == "skipped_by_policy"
        assert "self-closing tracker" in r.json()["detail"]["message"]
        orch.backlog_runner_dispatch.assert_not_awaited()
        r = c.patch("/api/pm/projects/viberpit/policy",
                    json={"policy": {"skip_self_closing_trackers": False}},
                    headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
        orch.backlog_runner_dispatch = AsyncMock(return_value={
            "status": "spawned", "session_id": "s-1", "session_name": None})
        orch.resolve_model_approval = AsyncMock(return_value=None)
        r = c.post(f"/api/pm/work-items/{wid}/hold/approve-escalation",
                   json={"model": "fable"}, headers=IDENTITY_HEADERS)
        assert r.status_code == 200, r.text
