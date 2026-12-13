"""/api/automations: list, events, sessions, PATCH validation, auth."""
from __future__ import annotations

import os
import tempfile
from contextlib import contextmanager
from unittest.mock import patch

H = {"Tailscale-User-Login": "testuser@example.com"}


@contextmanager
def _client():
    from fastapi.testclient import TestClient
    from server.app import create_app
    from server.sessions.orchestrator import SessionOrchestrator
    from server.tests.fakes.fake_factory import fake_sdk_factory
    # File-backed DB (not ``:memory:``): an in-memory SQLite gives each pooled
    # connection its OWN empty database, so a seed written on one connection is
    # invisible to the request read on another — an order-dependent flake. A real
    # file makes every connection share one DB. Same fix as the batch tests (#408).
    with tempfile.TemporaryDirectory() as tmp:
        db_url = f"sqlite+aiosqlite:///{tmp}/test.db"
        with patch.dict(os.environ, {"VIBERPIT_DB_URL": db_url,
                                     "VIBERPIT_DEV": "1", "VIBERPIT_TAILNET_ALLOWLIST": ""}):
            orch = SessionOrchestrator(sdk_factory=fake_sdk_factory())
            app = create_app(orchestrator=orch)
            with TestClient(app, raise_server_exceptions=False) as c:
                yield c


def test_list_includes_pr_doctor():
    with _client() as c:
        r = c.get("/api/automations", headers=H)
        assert r.status_code == 200
        ids = {a["id"] for a in r.json()}
        assert "pr-doctor" in ids
        pd = next(a for a in r.json() if a["id"] == "pr-doctor")
        assert pd["modes"][0] == "off"
        assert "configSchema" in pd and "status" in pd
        # The sessions list's foreground/background split reads this, published
        # rather than re-derived so the rule lives only in `work_class_of`.
        assert pd["workClass"] == "maintenance"
        br = next(a for a in r.json() if a["id"] == "backlog-runner")
        assert br["workClass"] == "development"


def test_list_status_reflects_live_ctx_counts():
    """The badge shows real status threaded from the orchestrator's live ctx —
    not a hardcoded 'idle'. Regression: list endpoint passed ``ctx=None``, so a
    busily-working runner always rendered idle."""
    from unittest.mock import AsyncMock

    from server.automations.backlog_runner import BacklogRunnerLoop

    # The backlog loop ticks immediately at startup and ends each tick with
    # ``_stash_counts``, which overwrites ``backlog_counts`` with real (zero)
    # counts from the empty test DB — racing the fake counts injected below on
    # slow runners (CI flake). Neuter the stash so the injected counts stand;
    # the pr-doctor sweep needs no patch (its poller sleeps 75s before cycle 1).
    with patch.object(BacklogRunnerLoop, "_stash_counts", new=AsyncMock()), _client() as c:
        # The HTTP layer talks to the async adapter; the live ctx lives on the
        # wrapped orchestrator (``._orch``) where the loops stash counts each tick.
        orch = c.app.state.sessions._orch
        orch._pr_doctor_ctx.pr_doctor_counts = {"failing": 2}
        orch._backlog_ctx.backlog_counts = {"in_flight": 1, "eligible": 3, "needs_human": 0}

        automations = c.get("/api/automations", headers=H).json()
        pd = next(a for a in automations if a["id"] == "pr-doctor")
        assert pd["status"]["level"] == "active"
        assert "2" in pd["status"]["text"]
        br = next(a for a in automations if a["id"] == "backlog-runner")
        assert br["status"]["level"] == "active"
        assert "1 work in flight" in br["status"]["text"]


def test_list_carries_products_for_the_runner_and_null_for_pr_doctor():
    """``AutomationStatus.products`` is a NEW field on the status (``counts``
    stays int-only) — present as a list for an automation whose status reports
    per-product rows, ``None`` for one that has no concept of products at all.

    It is published exactly ONCE, inside ``status`` (R3-8): a sibling top-level
    key beside ``status`` is a second copy of one fact that can only ever drift
    or be read by the wrong half of the web."""
    from unittest.mock import AsyncMock

    from server.automations.backlog_runner import BacklogRunnerLoop

    with patch.object(BacklogRunnerLoop, "_stash_counts", new=AsyncMock()), _client() as c:
        orch = c.app.state.sessions._orch
        orch._backlog_ctx.backlog_counts = {"in_flight": 1, "eligible": 3, "needs_human": 0}
        orch._backlog_ctx.backlog_products = {
            "kwgt-cairn": {"dispatch": "auto", "eligible": 3, "blocked": 0,
                           "untriaged": 0, "in_flight": 1, "cap": 1, "bounced": 2},
        }

        automations = c.get("/api/automations", headers=H).json()
        br = next(a for a in automations if a["id"] == "backlog-runner")
        assert br["status"]["products"] == [
            {"slug": "kwgt-cairn", "dispatch": "auto", "inFlight": 1,
             "cap": 1, "eligible": 3, "bounced": 2, "held": 0,
             "blocked": 0, "skipped": {}}]
        pd = next(a for a in automations if a["id"] == "pr-doctor")
        assert pd["status"]["products"] is None
        # Published once — no sibling copy beside ``status``.
        assert "products" not in br and "products" not in pd


def test_requires_auth():
    with _client() as c:
        assert c.get("/api/automations").status_code == 401


def test_patch_valid_mode_persists():
    with _client() as c:
        r = c.patch("/api/automations/pr-doctor", json={"enabled": True, "mode": "auto"}, headers=H)
        assert r.status_code == 200
        assert c.get("/api/automations", headers=H).json()[0]  # smoke
        pd = next(a for a in c.get("/api/automations", headers=H).json() if a["id"] == "pr-doctor")
        assert pd["enabled"] is True and pd["mode"] == "auto"


def test_a_pre_flip_runner_mode_reads_as_on_after_the_seed():
    """M4: the global vocabulary is ``off | on`` since policy phase 1, but a row
    written before the flip still STORED ``propose``/``auto``. Every acting read
    folds it, so the runner kept working — what did not fold was the row the
    operator sees here, which went on claiming a mode the UI no longer offers (and
    the mode select, hidden at two modes, gave them no way to correct it). The
    one-shot policy seed normalises the stored value as it consumes the row."""
    with _client() as c:
        async def _pre_flip_row():
            from sqlalchemy import select

            from server.db import db_session
            from server.db.models import Automation
            async with db_session() as db:
                row = (await db.execute(select(Automation).where(
                    Automation.id == "backlog-runner"))).scalar_one()
                row.enabled, row.mode = True, "auto"
                row.config = {"enabled_repos": []}
        c.portal.call(_pre_flip_row)

        def _runner():
            return next(a for a in c.get("/api/automations", headers=H).json()
                        if a["id"] == "backlog-runner")
        # No "reads ``auto`` first" assertion: the app's live runner loop shares
        # this event loop and its first tick runs the same seed, so between the
        # row write and a read it may already have normalised the row (it did,
        # under a loaded parallel run). What is pinned is the outcome: after the
        # seed the row the operator sees says ``on`` and carries no retired key.
        orch = c.app.state.sessions._orch
        c.portal.call(orch._backlog_seed_policies_once)
        row = _runner()
        assert row["mode"] == "on"
        assert "enabled_repos" not in (row.get("config") or {})


def test_patch_bad_mode_422():
    with _client() as c:
        assert c.patch("/api/automations/pr-doctor", json={"mode": "nope"}, headers=H).status_code == 422


def test_patch_bad_config_422():
    with _client() as c:
        r = c.patch("/api/automations/pr-doctor", json={"config": {"unknown": 1}}, headers=H)
        assert r.status_code == 422


def test_patch_unknown_automation_404():
    with _client() as c:
        assert c.patch("/api/automations/nope", json={"enabled": True}, headers=H).status_code == 404


def test_events_endpoint_empty_ok():
    with _client() as c:
        r = c.get("/api/automations/pr-doctor/events", headers=H)
        assert r.status_code == 200 and r.json() == []


def test_sessions_endpoint_returns_only_origin_matched():
    """GET /api/automations/{id}/sessions returns only sessions with matching origin."""
    from server.db import db_session
    from server.db.models import Session as DbSession

    async def _seed():
        async with db_session() as db:
            # Session spawned by pr-doctor automation
            db.add(DbSession(
                id="s-origin-match",
                name="pr-fix-session",
                account_name="acct1",
                cwd="/tmp",
                origin="pr-doctor",
                origin_ref="owner/repo#42",
            ))
            # Session with no origin (human-created) — must NOT appear
            db.add(DbSession(
                id="s-no-origin",
                name="manual-session",
                account_name="acct2",
                cwd="/tmp",
                origin=None,
            ))

    with _client() as c:
        # Seed on the app's OWN loop now that init_db has run. A bare
        # `asyncio.run` would touch the module-level engine's pool from a second
        # loop; that pool's asyncio.Queue binds to whichever loop first *awaits*
        # a checkout, so it only fails once startup saturates the pool.
        assert c.portal is not None
        c.portal.call(_seed)

        r = c.get("/api/automations/pr-doctor/sessions", headers=H)
        assert r.status_code == 200
        sessions = r.json()
        ids = [s["id"] for s in sessions]
        assert "s-origin-match" in ids
        assert "s-no-origin" not in ids
        matched = next(s for s in sessions if s["id"] == "s-origin-match")
        assert matched["originRef"] == "owner/repo#42"

        # 401 without auth header
        assert c.get("/api/automations/pr-doctor/sessions").status_code == 401


def test_list_reports_active_spawned_session_count():
    """GET /api/automations reports activeSessions = spawned sessions not ended/archived."""
    from server.db import db_session
    from server.db.models import Session as DbSession

    async def _seed():
        async with db_session() as db:
            # Two live spawned sessions (count), plus one ended and one archived (don't).
            db.add(DbSession(id="a-live-1", name="s1", account_name="x", cwd="/tmp",
                             status="in_progress", origin="pr-doctor"))
            db.add(DbSession(id="a-live-2", name="s2", account_name="x", cwd="/tmp",
                             status="idle", origin="pr-doctor"))
            db.add(DbSession(id="a-ended", name="s3", account_name="x", cwd="/tmp",
                             status="ended", origin="pr-doctor"))
            db.add(DbSession(id="a-archived", name="s4", account_name="x", cwd="/tmp",
                             status="archived", origin="pr-doctor"))
            # A live session spawned by a DIFFERENT automation must not be counted.
            db.add(DbSession(id="a-other", name="s5", account_name="x", cwd="/tmp",
                             status="idle", origin="backlog-runner"))

    with _client() as c:
        assert c.portal is not None
        c.portal.call(_seed)  # the app's own loop — see the note above
        automations = c.get("/api/automations", headers=H).json()
        pd = next(a for a in automations if a["id"] == "pr-doctor")
        assert pd["activeSessions"] == 2
        # An automation with no spawned sessions reports 0 (never null/absent).
        others = [a for a in automations if a["id"] != "pr-doctor"]
        assert all(isinstance(a["activeSessions"], int) for a in automations)
        assert all(a["activeSessions"] == 0 for a in others if a["id"] != "backlog-runner")
        br = next(a for a in automations if a["id"] == "backlog-runner")
        assert br["activeSessions"] == 1


# --------------------------------------------------------------------------- #
# Operator-triggered origins (#1268, #1269): registered for their engine        #
# ceiling and their config row, but with no control loop behind them.          #
# --------------------------------------------------------------------------- #

def test_the_pm_origins_offer_an_engine_selector_and_no_enable_toggle():
    """`pm-onboard` / `pm-classify` spawn sessions but are not ticked. They are
    registered so their audited ceiling is declared and an operator has somewhere
    to opt in — which means an `engine` field in the schema, and `operatorTriggered`
    so the card renders config without a switch that switches nothing."""
    with _client() as c:
        automations = {a["id"]: a for a in c.get("/api/automations", headers=H).json()}
        for origin in ("pm-onboard", "pm-classify"):
            a = automations[origin]
            assert a["operatorTriggered"] is True
            assert a["modes"] == []
            assert a["enginePolicy"] == "codex_allowed"
            engine_field = next(f for f in a["configSchema"] if f["key"] == "engine")
            assert engine_field["choices"] == ["claude_code", "codex"]
            assert engine_field["default"] == "claude_code"


def test_a_looped_automation_is_not_marked_operator_triggered():
    with _client() as c:
        automations = {a["id"]: a for a in c.get("/api/automations", headers=H).json()}
        assert automations["pr-doctor"]["operatorTriggered"] is False
        assert automations["backlog-runner"]["operatorTriggered"] is False


def test_patching_enabled_on_an_operator_triggered_origin_is_422():
    """There is no loop to enable, so persisting `enabled` would record a state
    no reader consults — refused rather than silently accepted."""
    with _client() as c:
        r = c.patch("/api/automations/pm-classify", json={"enabled": True}, headers=H)
        assert r.status_code == 422
        assert "no control loop" in r.json()["detail"]
        assert c.patch("/api/automations/pm-classify",
                       json={"schedule": {"kind": "every", "minutes": 30}},
                       headers=H).status_code == 422


def test_patching_the_engine_on_an_operator_triggered_origin_persists():
    """The half that DOES apply: the ceiling's own config field."""
    with _client() as c:
        r = c.patch("/api/automations/pm-onboard",
                    json={"config": {"engine": "codex"}}, headers=H)
        assert r.status_code == 200, r.text
        assert r.json()["config"]["engine"] == "codex"
        assert c.patch("/api/automations/pm-onboard",
                       json={"config": {"engine": "gemini"}},
                       headers=H).status_code == 422


def test_list_disconnected_telemetry_is_unknown_and_count_is_not_zero():
    from unittest.mock import AsyncMock
    with _client() as c:
        with patch.object(c.app.state.sessions, "automation_overview",
                          new=AsyncMock(side_effect=ConnectionError("private detail"))):
            response = c.get("/api/automations", headers=H)
        assert response.status_code == 200
        for automation in response.json():
            assert automation["status"]["level"] == "unknown"
            assert automation["actionableCount"] is None
            assert "private detail" not in automation["status"]["text"]
            assert "enabled" in automation and "mode" in automation


def test_list_uses_one_overview_for_counts_and_missing_entries_are_unknown():
    from unittest.mock import AsyncMock
    with _client() as c:
        overview = AsyncMock(return_value={
            "statuses": {"pr-doctor": {"text": "all PRs green", "level": "idle",
                                       "counts": {"failing": 0}, "products": None}},
            "actionableCounts": {"pr-doctor": 0, "backlog-runner": 4, "error-triage": 7},
            "maintenanceCounts": {"error-triage": 47},
        })
        with patch.object(c.app.state.sessions, "automation_overview", new=overview):
            response = c.get("/api/automations", headers=H)
        assert response.status_code == 200
        overview.assert_awaited_once()
        rows = {a["id"]: a for a in response.json()}
        assert rows["pr-doctor"]["status"]["level"] == "idle"
        # A fresh DB has every automation disabled, so its decisions are parked
        # rather than badged (#2936); the enabled pass-through is covered below.
        assert rows["pr-doctor"]["actionableCount"] == 0
        assert rows["pr-doctor"]["parkedCount"] == 0
        assert rows["backlog-runner"]["actionableCount"] == 0
        assert rows["backlog-runner"]["parkedCount"] == 4
        assert rows["pm-sync"]["status"]["level"] == "unknown"
        assert rows["pm-sync"]["actionableCount"] is None
        assert rows["pm-sync"]["parkedCount"] is None
        # Decisions badge; housekeeping rides beside it and is None when the
        # daemon predates the split (2026-10-01 Delivery critique, P0).
        assert rows["error-triage"]["parkedCount"] == 7
        assert rows["error-triage"]["maintenanceCount"] == 47
        assert rows["pr-doctor"]["maintenanceCount"] is None


def test_list_suppresses_obsolete_waits_when_off_without_hiding_human_decisions():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from server.api.automations import list_automations

    async def check():
        # Disabling new automation work never resolves an existing human decision.
        cases = [
            (False, "auto", "schedule", 0, 0, False),
            (True, "off", "schedule", 1, 0, False),
            (False, "auto", "capacity", 1, 0, False),
            (False, "auto", "human", 0, 0, True),
            (True, "off", "human", 0, 0, True),
            (False, "auto", "human", 1, 0, True),
            (False, "auto", "human", 0, 2, True),
            (True, "auto", "schedule", 0, 0, True),
        ]
        for enabled, mode, reason, live, actionable, expected_wait in cases:
            observed = {"level": "error", "text": "Observed failure",
                        "counts": {"failing": 2}, "products": None,
                        "waitingReason": reason}
            row = SimpleNamespace(enabled=enabled, mode=mode, config={},
                                  schedule=None, last_active_at=None)
            overview = AsyncMock(return_value={"statuses": {"pr-doctor": observed},
                                               "actionableCounts": {"pr-doctor": actionable}})
            request = SimpleNamespace(app=SimpleNamespace(
                state=SimpleNamespace(sessions=SimpleNamespace(automation_overview=overview))))
            db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(
                all=lambda: [("pr-doctor", live)])))
            with patch("server.api.automations._row", new=AsyncMock(return_value=row)):
                rows = await list_automations(request, _identity="test", db=db)
            automation = next(a for a in rows if a["id"] == "pr-doctor")
            assert ("waitingReason" in automation["status"]) is expected_wait
            assert observed["waitingReason"] == reason  # shared snapshot is untouched
            assert automation["status"]["counts"] == observed["counts"]
            assert automation["status"]["text"] == observed["text"]
            assert automation["status"]["level"] == "error"
            assert automation["activeSessions"] == live
            # A paused automation's decisions are parked, not waiting on the
            # operator (#2936) — the human wait above is a separate signal.
            paused = not enabled or mode == "off"
            assert automation["paused"] is paused
            assert automation["actionableCount"] == (0 if paused else actionable)
            assert automation["parkedCount"] == (actionable if paused else 0)
    asyncio.run(check())


def test_list_parks_a_paused_automations_decisions_out_of_the_badge():
    """#2936: Session Feedback was disabled yet its 50 pending reports were 50 of
    the Delivery badge's 52. A paused automation publishes ``actionableCount: 0``
    and the decisions as ``parkedCount``; they stay listed and actionable on its
    own page. An unknown count stays unknown either way."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from server.api.automations import list_automations

    async def listed(enabled, mode, count):
        row = SimpleNamespace(enabled=enabled, mode=mode, config={},
                              schedule=None, last_active_at=None)
        overview = AsyncMock(return_value={
            "statuses": {}, "actionableCounts": {"session-feedback": count},
            "maintenanceCounts": {"session-feedback": 3}})
        request = SimpleNamespace(app=SimpleNamespace(
            state=SimpleNamespace(sessions=SimpleNamespace(automation_overview=overview))))
        db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [])))
        with patch("server.api.automations._row", new=AsyncMock(return_value=row)):
            rows = await list_automations(request, _identity="test", db=db)
        return next(a for a in rows if a["id"] == "session-feedback")

    async def check():
        disabled = await listed(False, "file", 50)
        assert (disabled["paused"], disabled["actionableCount"], disabled["parkedCount"]) == (True, 0, 50)
        assert disabled["maintenanceCount"] == 3
        off = await listed(True, "off", 50)
        assert (off["paused"], off["actionableCount"], off["parkedCount"]) == (True, 0, 50)
        running = await listed(True, "file", 50)
        assert (running["paused"], running["actionableCount"], running["parkedCount"]) == (False, 50, 0)
        unknown = await listed(False, "file", None)
        assert (unknown["actionableCount"], unknown["parkedCount"]) == (None, None)
    asyncio.run(check())


# --- enabled_repos is stored canonical, never as a rename alias -------------
# GitHub forwards a renamed repo forever, so an operator (or a config written
# before the rename) can persist a slug that silently becomes a SECOND identity
# for a repo already in the list. pr-doctor keys its jobs on "owner/repo#N", so
# the duplicate spawned two concurrent sessions on one PR. Canonicalize on the
# write path and the alias can never be stored in the first place.

from server.github import repo_canon  # noqa: E402  (module-level block above is fixtures)


def _fake_gh(mapping):
    """A ``gh`` stub answering the aliased canonical-name query it was given."""
    import json as _json
    import re as _re

    field = _re.compile(r'(r\d+): repository\(owner: "([^"]+)", name: "([^"]+)"\)')

    def run(args, **kw):
        data = {}
        for alias, owner, name in field.findall(kw.get("input") or ""):
            canonical = mapping.get(f"{owner}/{name}")
            data[alias] = {"nameWithOwner": canonical} if canonical else None

        class P:
            returncode = 0
            stdout = _json.dumps({"data": data})
            stderr = ""

        return P()

    return run


def test_patching_enabled_repos_stores_the_canonical_name_not_the_alias():
    gh = _fake_gh({"acme/old-name": "acme/new-name",
                   "acme/new-name": "acme/new-name",
                   "cairnea/KinDash": "cairnea/KinDash"})
    with _client() as c, patch.object(repo_canon.gitrepos, "_run_gh", gh):
        r = c.patch("/api/automations/pr-doctor", headers=H, json={"config": {
            "enabled_repos": ["acme/old-name", "cairnea/KinDash",
                              "acme/new-name"]}})
        assert r.status_code == 200
        assert r.json()["config"]["enabled_repos"] == [
            "acme/new-name", "cairnea/KinDash"]


def test_an_unreachable_github_still_persists_the_operators_repo_list():
    """Fail OPEN: canonicalization is a correction, not a gate. A config write
    that 500s (or silently drops repos) because GitHub blipped is far worse than
    an alias that gets corrected on the next write."""
    def boom(args, **kw):
        raise OSError("network down")

    repos = ["acme/old-name", "cairnea/KinDash"]
    with _client() as c, patch.object(repo_canon.gitrepos, "_run_gh", boom):
        r = c.patch("/api/automations/pr-doctor", headers=H,
                    json={"config": {"enabled_repos": list(repos)}})
        assert r.status_code == 200
        assert r.json()["config"]["enabled_repos"] == repos


def test_expected_mismatch_refuses_the_whole_config_write():
    with _client() as c:
        r = c.patch("/api/automations/pr-doctor", headers=H, json={
            "config": {"enabled_repos": ["acme/a"]}, "expected": {"enabled_repos": ["x/stale"]}})
        assert r.status_code == 409
        assert r.json()["detail"]["error"] == "config_expectation_mismatch"
        rows = {a["id"]: a for a in c.get("/api/automations", headers=H).json()}
        assert rows["pr-doctor"]["config"].get("enabled_repos") != ["acme/a"]


def test_expected_matching_the_default_allows_the_write_and_empty_list_is_all_repos():
    gh = _fake_gh({"acme/a": "acme/a"})
    with _client() as c, patch.object(repo_canon.gitrepos, "_run_gh", gh):
        r = c.patch("/api/automations/pr-doctor", headers=H, json={
            "config": {"enabled_repos": ["acme/a"]}, "expected": {"enabled_repos": []}})
        assert r.status_code == 200 and r.json()["config"]["enabled_repos"] == ["acme/a"]
        r = c.patch("/api/automations/pr-doctor", headers=H, json={
            "config": {"enabled_repos": []}, "expected": {"enabled_repos": ["acme/a"]}})
        assert r.status_code == 200 and r.json()["config"]["enabled_repos"] == []


def test_expected_write_validates_against_the_schema_and_repo_existence():
    gh = _fake_gh({"acme/a": "acme/a"})
    with _client() as c, patch.object(repo_canon.gitrepos, "_run_gh", gh):
        r = c.patch("/api/automations/pr-doctor", headers=H, json={
            "config": {"no_such_key": 1}, "expected": {"no_such_key": None}})
        assert r.status_code == 409  # unknown key never matches
        r = c.patch("/api/automations/pr-doctor", headers=H, json={
            "config": {"enabled_repos": "not-a-list"}, "expected": {"enabled_repos": []}})
        assert r.status_code == 422
        r = c.patch("/api/automations/pr-doctor", headers=H, json={
            "config": {"enabled_repos": ["acme/a", "acme/ghost"]},
            "expected": {"enabled_repos": []}})
        assert r.status_code == 422 and "acme/ghost" in r.json()["detail"]["message"]


def test_expected_without_config_is_refused():
    with _client() as c:
        r = c.patch("/api/automations/pr-doctor", headers=H,
                    json={"enabled": True, "expected": {"enabled_repos": []}})
        assert r.status_code == 422


def test_config_schema_publishes_the_editing_surface():
    """spec 2026-09-20 D7: a field owned by Delivery → Capacity says so on the wire,
    so the generic Config tab can render it read-only instead of as a second editor."""
    with _client() as c:
        rows = {a["id"]: a for a in c.get("/api/automations", headers=H).json()}
        runner = {f["key"]: f for f in rows["backlog-runner"]["configSchema"]}
        assert runner["max_concurrent"]["surface"] == "capacity"
        assert runner["max_concurrent"]["label"] == "Runner ceiling"
        assert runner["max_spawns_per_day"]["surface"] == "capacity"
        assert runner["max_spawns_per_day"]["label"] == "Daily budget"
        assert runner["max_issues_per_pr"]["surface"] == "config"
        governor = {f["key"]: f for f in rows["capacity-governor"]["configSchema"]}
        assert {governor["push_level"]["surface"], governor["sessions_per_account"]["surface"]} == {"capacity"}


def test_patch_partial_config_keeps_the_other_stored_keys():
    """A partial config PATCH is a merge, not a reset: the push-level radio sends
    {push_level} alone and must not put sessions_per_account back to its default."""
    with _client() as c:
        r = c.patch("/api/automations/capacity-governor", headers=H,
                    json={"config": {"push_level": "steady", "sessions_per_account": 3}})
        assert r.status_code == 200, r.text
        r = c.patch("/api/automations/capacity-governor", headers=H, json={"config": {"push_level": "max"}})
        assert r.status_code == 200, r.text
        assert r.json()["config"] == {"push_level": "max", "sessions_per_account": 3,
                                       "hysteresis_ticks": 2}


def test_patch_runner_ceiling_above_the_global_cap_is_422():
    """spec 2026-09-20 §6: runner ceiling <= effective global cap. A fresh DB has no
    hosts and no attention ceiling, so the effective cap is the default 5."""
    with _client() as c:
        ok = c.patch("/api/automations/backlog-runner", headers=H, json={"config": {"max_concurrent": 5}})
        assert ok.status_code == 200, ok.text
        r = c.patch("/api/automations/backlog-runner", headers=H, json={"config": {"max_concurrent": 6}})
        assert r.status_code == 422, r.text
        assert "exceeds the effective global cap (5)" in r.json()["detail"]
        # Nothing was written by the refused request.
        rows = {a["id"]: a for a in c.get("/api/automations", headers=H).json()}
        assert rows["backlog-runner"]["config"]["max_concurrent"] == 5


def test_patch_with_mode_and_an_over_cap_ceiling_leaves_the_mode_unchanged():
    """M10: a PATCH body can carry both `mode` and `config` in one request. When
    the config half is refused (over-cap ceiling) the whole PATCH must 422 —
    nothing partially applies, so the mode stays whatever it already was."""
    with _client() as c:
        ok = c.patch("/api/automations/backlog-runner", headers=H,
                     json={"mode": "on", "config": {"max_concurrent": 5}})
        assert ok.status_code == 200, ok.text

        r = c.patch("/api/automations/backlog-runner", headers=H,
                    json={"mode": "off", "config": {"max_concurrent": 6}})
        assert r.status_code == 422, r.text

        rows = {a["id"]: a for a in c.get("/api/automations", headers=H).json()}
        assert rows["backlog-runner"]["mode"] == "on"
        assert rows["backlog-runner"]["config"]["max_concurrent"] == 5


def test_patch_merge_ignores_an_unknown_key_stranded_on_the_stored_row():
    """Fix wave M4: an old row can carry a key its (narrowed) schema no longer
    knows — e.g. a field a later migration dropped without adding it to
    `retired_config_keys`. Merging that stale key back in for validation would
    422 every partial PATCH forever, since nothing ever clears it. The merge
    must drop unknown stored keys before validating.

    Startup's `ensure_rows()` already inserted this row (enabled=False, no
    config) before the request path runs, so the seed UPDATES the existing row
    rather than inserting a second one with the same primary key."""
    from sqlalchemy import select

    from server.db import db_session
    from server.db.models import Automation as AutomationRow

    async def _seed():
        async with db_session() as db:
            row = (await db.execute(select(AutomationRow).where(
                AutomationRow.id == "capacity-governor"))).scalar_one()
            row.enabled = True
            row.config = {"push_level": "steady", "zombie": 1}

    with _client() as c:
        assert c.portal is not None
        c.portal.call(_seed)

        r = c.patch("/api/automations/capacity-governor", headers=H,
                    json={"config": {"push_level": "max"}})
        assert r.status_code == 200, r.text
        assert "zombie" not in r.json()["config"]


# --- Job dials (/api/automations/jobs) --------------------------------------------

def _db_rows(c) -> dict:
    async def _read():
        from sqlalchemy import select

        from server.db import db_session
        from server.db.models import Automation
        async with db_session() as db:
            return {r.id: (r.enabled, r.mode)
                    for r in (await db.execute(select(Automation))).scalars().all()}
    return c.portal.call(_read)


def _audit_rows(c, type_: str) -> list:
    async def _read():
        from sqlalchemy import select

        from server.db import db_session
        from server.db.models import AuditEvent
        async with db_session() as db:
            return [e.detail for e in (await db.execute(
                select(AuditEvent).where(AuditEvent.type == type_))).scalars().all()]
    return c.portal.call(_read)


def test_jobs_endpoint_shape():
    with _client() as c:
        r = c.get("/api/automations/jobs", headers=H)
        assert r.status_code == 200
        jobs = r.json()
        assert [j["label"] for j in jobs] == [
            "Keep work moving", "Land PRs", "Look after sessions",
            "Keep the board in sync", "Plan ahead", "Report problems"]
        prs = next(j for j in jobs if j["id"] == "prs")
        assert prs["rung"] == "Off" and prs["available"] == ["Off", "Watch", "Suggest", "Act"]
        assert prs["custom"] == [] and prs["heldBack"] == [] and prs["lastAction"] is None
        assert prs["promise"] == "keep PRs green and mergeable; watch CI and deploys."
        pd = next(e for e in prs["engines"] if e["id"] == "pr-doctor")
        assert pd["mode"] == "off" and pd["rung"] == "Off"
        assert pd["recommendedMode"] == "auto" and pd["recommendedRung"] == "Act"
        assert pd["custom"] is False and pd["name"]
        # Ladder order, not rung order: Task 5 renders from this map.
        assert list(pd["rungs"].items()) == [("off", "Off"), ("auto", "Act"), ("propose", "Suggest")]


def test_jobs_needs_you_sums_actionable_counts_and_parks_paused_engines():
    from unittest.mock import AsyncMock
    with _client() as c:
        async def _seed():
            from server.db import db_session
            from server.db.models import Automation
            async with db_session() as db:
                for i, mode in (("pr-doctor", "auto"), ("cicd-doctor", "propose")):
                    row = await db.get(Automation, i)
                    if row is None:
                        db.add(Automation(id=i, enabled=True, mode=mode))
                    else:
                        row.enabled, row.mode = True, mode
        c.portal.call(_seed)
        overview = AsyncMock(return_value={"statuses": {}, "actionableCounts": {
            "pr-doctor": 2, "cicd-doctor": 1, "deploy-monitor": 5}})
        with patch.object(c.app.state.sessions, "automation_overview", new=overview):
            jobs = {j["id"]: j for j in c.get("/api/automations/jobs", headers=H).json()}
        # deploy-monitor is switched off: its 5 are parked, not counted.
        assert jobs["prs"]["needsYou"] == 3
        with patch.object(c.app.state.sessions, "automation_overview",
                          new=AsyncMock(side_effect=ConnectionError("down"))):
            jobs = {j["id"]: j for j in c.get("/api/automations/jobs", headers=H).json()}
        assert jobs["prs"]["needsYou"] is None


def test_jobs_last_action_is_the_newest_info_or_warn_event():
    with _client() as c:
        async def _seed():
            from datetime import datetime, timedelta, timezone

            from server.db import db_session
            from server.db.models import AutomationEvent
            now = datetime.now(timezone.utc)
            async with db_session() as db:
                db.add(AutomationEvent(automation_id="pr-doctor", level="info",
                                       summary="old", ts=now - timedelta(minutes=5)))
                db.add(AutomationEvent(automation_id="cicd-doctor", level="warn",
                                       summary="newest", ts=now - timedelta(minutes=1)))
                db.add(AutomationEvent(automation_id="pr-doctor", level="error",
                                       summary="an error is not an action", ts=now))
        c.portal.call(_seed)
        prs = next(j for j in c.get("/api/automations/jobs", headers=H).json()
                   if j["id"] == "prs")
        assert prs["lastAction"]["text"] == "newest"
        assert prs["lastAction"]["automationId"] == "cicd-doctor"
        # An explicit UTC offset (``iso_utc``): a bare naive isoformat reads as local time.
        assert prs["lastAction"]["at"].endswith("+00:00")


def test_set_job_dry_run_writes_nothing():
    with _client() as c:
        before = _db_rows(c)
        r = c.post("/api/automations/jobs/prs", json={"level": "Act", "dryRun": True}, headers=H)
        assert r.status_code == 200
        changes = {ch["id"]: ch for ch in r.json()["changes"]}
        assert changes["pr-doctor"] == {"id": "pr-doctor", "before": "off", "after": "auto"}
        assert changes["cicd-doctor"]["after"] == "propose"
        assert r.json()["failures"] == []
        assert _db_rows(c) == before
        assert _audit_rows(c, "automation.job.set") == []


def test_set_job_writes_rows_and_one_audit():
    with _client() as c:
        r = c.post("/api/automations/jobs/prs", json={"level": "Act"}, headers=H)
        assert r.status_code == 200, r.text
        rows = _db_rows(c)
        assert rows["pr-doctor"] == (True, "auto")
        assert rows["cicd-doctor"] == (True, "propose")
        assert rows["deploy-monitor"] == (True, "file")
        audits = _audit_rows(c, "automation.job.set")
        assert len(audits) == 1
        assert audits[0]["job"] == "prs" and audits[0]["level"] == "Act"
        assert {ch["id"] for ch in audits[0]["changes"]} == {
            "pr-doctor", "cicd-doctor", "deploy-monitor"}
        assert _audit_rows(c, "automation.config") == []
        prs = next(j for j in c.get("/api/automations/jobs", headers=H).json()
                   if j["id"] == "prs")
        assert prs["rung"] == "Act" and prs["custom"] == []
        assert prs["heldBack"] == ["CI auto-repair waits for you"]


def test_set_job_rejects_unavailable_level():
    with _client() as c:
        r = c.post("/api/automations/jobs/problems", json={"level": "Act"}, headers=H)
        assert r.status_code == 422
        assert c.post("/api/automations/jobs/nope", json={"level": "Off"},
                      headers=H).status_code == 404


def test_set_job_reports_state_change_failure_and_keeps_writes():
    import time

    from server.automations.context import AutomationContext
    from server.automations.registry import registry

    async def _boom(**_kw):
        raise RuntimeError("boom")

    # ``emit`` runs for real (a stub hid the SQLite busy-timeout stall behind the
    # request's uncommitted writes): it must return promptly and the failure must
    # be emitted, not raised.
    real_emit = AutomationContext.emit
    calls: list[tuple] = []

    async def _spy(self, *a, **k):
        t0 = time.monotonic()
        await real_emit(self, *a, **k)
        calls.append((a, k, time.monotonic() - t0))

    with _client() as c, patch.object(registry.get("cicd-doctor"), "on_state_change",
                                      new=_boom), \
            patch.object(AutomationContext, "emit", new=_spy):
        r = c.post("/api/automations/jobs/prs", json={"level": "Act"}, headers=H)
        assert r.status_code == 200
        assert r.json()["failures"] == [{"id": "cicd-doctor", "error": "boom"}]
        failed = [x for x in calls if x[0][1] == "on_state_change failed"]
        assert failed and failed[0][2] < 5
        rows = _db_rows(c)
        assert rows["pr-doctor"] == (True, "auto")
        assert rows["cicd-doctor"] == (True, "propose")
        assert rows["deploy-monitor"] == (True, "file")


def test_apply_recommended_writes_every_engine_and_one_audit():
    with _client() as c:
        dry = c.post("/api/automations/jobs/recommended", json={"dryRun": True}, headers=H)
        assert dry.status_code == 200
        assert {ch["id"] for ch in dry.json()["changes"]} >= {"pr-doctor", "error-triage"}
        assert _audit_rows(c, "automation.job.set") == []
        r = c.post("/api/automations/jobs/recommended", json={}, headers=H)
        assert r.status_code == 200
        rows = _db_rows(c)
        assert rows["pr-doctor"] == (True, "auto")
        assert rows["cicd-doctor"] == (True, "propose")
        audits = _audit_rows(c, "automation.job.set")
        assert len(audits) == 1 and audits[0]["job"] == "recommended"
        assert _audit_rows(c, "automation.config") == []
        jobs = c.get("/api/automations/jobs", headers=H).json()
        assert all(j["custom"] == [] for j in jobs)


def test_patch_mode_change_is_audited_with_its_before_value():
    """The shared write path snapshots the row BEFORE assigning the mode; the old
    inline PATCH snapshotted after it, so a mode change never reached the audit."""
    with _client() as c:
        r = c.patch("/api/automations/pr-doctor", json={"mode": "propose"}, headers=H)
        assert r.status_code == 200
        audits = [a for a in _audit_rows(c, "automation.config") if a["id"] == "pr-doctor"]
        assert len(audits) == 1
        assert audits[0]["mode"] == {"before": None, "after": "propose"}


def _seed_products(c, products: list[tuple[str, str, dict]]) -> None:
    async def _seed():
        from server.db import db_session
        from server.db.models import Project
        async with db_session() as db:
            for slug, state, policy in products:
                db.add(Project(slug=slug, name=slug, onboarding_state=state,
                               automation_policy=policy))
    c.portal.call(_seed)


def test_jobs_held_back_carries_the_cautious_caveats_for_live_products():
    with _client() as c:
        c.post("/api/automations/jobs/board", json={"level": "Act"}, headers=H)
        c.post("/api/automations/jobs/plan", json={"level": "Act"}, headers=H)
        _seed_products(c, [("bold-one", "live", {"risk_tolerance": "bold"}),
                           # Not live yet: its cautious default says nothing.
                           ("new-one", "registered", None)])
        jobs = {j["id"]: j for j in c.get("/api/automations/jobs", headers=H).json()}
        assert "cautious products: board tidying is recommended, not applied" \
            not in jobs["board"]["heldBack"]
        assert "cautious products: every spec and plan gate waits for you" \
            not in jobs["plan"]["heldBack"]
        _seed_products(c, [("careful", "live", {"risk_tolerance": "cautious"})])
        jobs = {j["id"]: j for j in c.get("/api/automations/jobs", headers=H).json()}
        assert jobs["board"]["heldBack"][-1] == \
            "cautious products: board tidying is recommended, not applied"
        assert jobs["plan"]["heldBack"][-1] == \
            "cautious products: every spec and plan gate waits for you"


def test_jobs_report_how_many_products_dispatch_automatically():
    with _client() as c:
        jobs = {j["id"]: j for j in c.get("/api/automations/jobs", headers=H).json()}
        assert jobs["work"]["autoDispatchProducts"] == 0
        assert jobs["prs"]["autoDispatchProducts"] is None
        _seed_products(c, [("a", "live", {"dispatch": "auto"}),
                           ("b", "live", {"dispatch": "propose"}),
                           ("c", "live", None),
                           # Still onboarding: a stored `auto` dispatches nothing.
                           ("d", "registered", {"dispatch": "auto"})])
        jobs = {j["id"]: j for j in c.get("/api/automations/jobs", headers=H).json()}
        assert jobs["work"]["autoDispatchProducts"] == 1
