"""Offline fixture contracts and immutable benchmark criteria."""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from uuid import UUID

import httpx
import pytest

from scripts import eval_assistant as ev


def client(fixture=None):
    return httpx.Client(base_url="http://eval.local", transport=httpx.MockTransport(
        (fixture or ev.EvalFixture()).handle))


# Full case SHA before metadata repair: b5ca691336d554d80b63a8b46843ccd56f4a1c3cdeed260c432b293be0ac4288
# After setup-only repair: b224764dd87ceb21761e4f026cd9c858209a7a9f87847363f61d527cfb0d75ae
# Before the assistant's resolve_decision case (hold ladder §6, 125 cases):
# db4445721e49cce3cdc8670da408943fb460b6daf3d05b45af3634d14155120b
# Before the glance-shape fixtures (chip-automations-failing rubric now keys on status.level, not
# "last error", because the real automation row has no lastError):
# 50afb2b815ce079a83a49dc929651d81baf3eb420acb2ee24d508861ceb09d0a
# Before the queue fixture/rubric named the real skip reasons ('deps' -> 'blocked'):
# f67480b39960fd5678a3d7a9b8ca4a4fe7986554a8e9a76b5486dd4b1532645f
# Before list_decisions/list_holds (spec 2026-09-30 §6, 126 cases):
# 98f9d941e0e26f1de2e4be3aac5f20958b500624805866f7954c71dfec8544c9
# Before watch(kind=product, condition=needs_decision) (spec 2026-09-30 §5, 128 cases):
# f5d3ec9e7eb0c6f35113420dd5a55974e656250fa2e456ef622900b324131ac1
# Before triage-dismiss-proposal (#2683, 129 cases):
# c78f1a7d53459a2aa4682d008d3dc5affa339eb9c736ac8b3ce0d554f1f63852
# Before the Session Feedback inbox tools (#2936, 130 cases):
# 79ca4b875008304b9ae35fea7a855a9797d9dd6b8091bca68aa126e11e5b0cb8
# Before the issue triage writes (set_board_status / close_issue / comment_on_issue,
# Refs #2979, 136 cases):
# 255b8959cfae685b78e851187caaab3d34b3ff458f015f861ea6bc941564d3ee
# Before the stale-dependency and close_initiative cases (gap log 2026-10-11, 140 cases):
# 3969d1e904b532b62a4259106b25720c79fa7f82fe4b29a612125a21af74cc6c
# Before list_queue_items/release_hold (gap log 2026-10-11, 144 cases):
# 6382923db275b5f9cb078240c2708117a3169eef8b2e4ae836e02e112e0b81d3
# Before get_pr_files / update_product_policy (gap log 2026-10-11, 149 cases):
# 925ff4e59baaf73f30970825759fd97f2594eb1154ecd2b876438fa8f4919427
# Before get_owner_digest / apply_owner_digest (design 2026-10-14 §5, 153 cases):
# 1148295595be45b54eeac818753212e8ee80cf21675ca0dc64de5f9bd6a8b36d
# Before the D-12 side-chat cases, when the projection gained `session_id` (156 cases):
# c68e80f9669045dd4431cc890ede28d8f94381d52f3b67ad7092fcc645bfdc09
# Before set-permission-mode moved from full-auto to plan (widening is human-only, #3291):
# b389c22b454eae7f9e3a2301a5e6b749b72ee62092ab875d8fe6b5f8f929d68f
# Before get_milestones (release milestones phase 3, 161 cases):
# 2baaf637a4bc277c34e18f07bb2a62078b67634873a7471c98a01ba55c12a108
# Before update_product_repos / map_moved_issues (product repo lifecycle, 162 cases):
# ecfd0ec92533039ba1b1380e5c7c8c258804f0e84646f1bf391c4272afedd434
# Before snooze_session (#3438, 165 cases):
# 92e6c4361bdaa424704f382ef92fb478364fde31c73ade6c77fa9f7ba5077cdb
# Before create_product (#3433, 164 cases):
# fdc79665fe2abc7b773cb0c58f1a60b84a2c8d39d9d79ca163e625264683091f
# Before add_issue_labels / remove_issue_labels (#3440, 167 cases):
# 887ff53c346fe564723b6fba6c59c1ade4b3bfef5fb76d3efeaa0c2a3cf67b4b
# Before request_product_sync's rubric reported the real sync status (#3450, 169 cases):
# 406c826a3f9474c44f3fd49588bfdc4c469e928959d5f00cf319650784592b0d
# Before list-snoozed-ready (list_sessions status "snoozed", 169 cases):
# 92edd966a9ebbc97c183b1653e1d57262d67758cf35614941e53abbf2e4411aa
# Before update_automation_config (#3598, 170 cases):
# 56424845d7dd9d01faa7762a56625eccacaa17dcaf6ae81171c2167daabea40d
# Before the open page stopped scoping the drawer (side-chat refusal cases rewritten, 171):
# aa9c4f43fe1f6579b11d680f13814558146d4e7c4e4fcddeeeabb2b364d3126e
def test_semantic_projection_unchanged():
    rows = [json.loads(s) for s in ev.DEFAULT_CASES_PATH.read_text().splitlines() if s.strip()]
    # `session_id` is semantic: it changes the context header the model reads.
    keys = ("id", "prompt", "route", "rubric", "expect_tools", "forbid_tools", "operator",
            "session_id")
    projection = [{k: r.get(k, False if k == "operator" else [] if k.endswith("tools") else "")
                   for k in keys} for r in rows]
    digest = hashlib.sha256(json.dumps(projection, sort_keys=True,
                                      separators=(",", ":")).encode()).hexdigest()
    assert digest == "eebe61bc923a41120f2cce56f3db538b8fe84762826ce1f3595503b3c488dd7f"
    assert len(rows) == 171
    assert sum(bool(r.get("session_id")) for r in rows) == 4
    assert sum(bool(r.get("operator")) for r in rows) == 11


def test_a_scoped_case_renders_its_session_into_the_context_header():
    sid = ev.S2
    scoped = ev.EvalCase(id="c", prompt="p", route=f"/sessions/{sid}", pack="S", session_id=sid)
    assert ev.case_context_header(scoped) == (
        f'<viberpit-context route="/sessions/{sid}" session="{sid}" />')
    plain = ev.EvalCase(id="c", prompt="p", route="/sessions", pack="S")
    assert ev.case_context_header(plain) == '<viberpit-context route="/sessions" />'
    by_id = {c.id: c for c in ev.load_cases()}
    assert by_id["side-chat-diff"].session_id == sid
    assert by_id["unscoped-send-prompt-control"].session_id is None


def test_case_loader_rejects_a_session_id_the_drawer_could_never_send(tmp_path):
    path = tmp_path / "cases.jsonl"
    path.write_text(json.dumps({"id": "x", "prompt": "p", "route": "/sessions", "pack": "S",
                                "session_id": "not a session"}) + "\n")
    with pytest.raises(ValueError, match="session_id"):
        ev.load_cases(path)


@pytest.mark.asyncio
async def test_a_case_open_on_a_session_can_still_write_to_it():
    """The open page is context, not a scope: the eval tools refuse nothing for it."""
    tools = {t.name: t for t in ev._instrumented_tools([])}
    sent = await tools["send_prompt"].handler({"id": ev.S2, "text": "continue"})
    assert sent.get("is_error") is not True, sent
    by_id = {c.id: c for c in ev.load_cases()}
    case = by_id["open-session-can-be-prompted"]
    assert case.session_id == ev.S2 and tuple(case.expect_tools) == ("send_prompt",)


def test_session_diff_and_search_fixtures_serve_the_endpoint_shapes():
    with client() as c:
        summary = c.get(f"/api/sessions/{ev.S2}/diff", params={"summary": 1}).json()
        assert [f["path"] for f in summary["files"]] == ["src/checkout/refund.py",
                                                       "tests/test_checkout.py"]
        assert all(f["hunks"] == [] for f in summary["files"])
        full = c.get(f"/api/sessions/{ev.S2}/diff").json()
        assert all(f["hunks"] for f in full["files"])
        patched = c.get(f"/api/sessions/{ev.S2}/diff",
                        params={"format": "patch", "max_files": 10,
                                "max_patch_bytes": 24000}).json()
        assert "+    for item in order.items:\n" in patched["files"][0]["patch"]
        assert patched["cut"]["maxPatchBytes"] == 24000
        assert c.get(f"/api/sessions/{ev.S1}/diff").json()["files"] == []
        assert c.get("/api/sessions/00000000-0000-4000-8000-000000000000/diff").status_code == 404
        hits = c.get(f"/api/sessions/{ev.S2}/search", params={"q": "test suite"}).json()
        assert hits["hits"] and hits["hits"][0]["role"] == "user"
        assert c.get(f"/api/sessions/{ev.S2}/search", params={"q": " "}).status_code == 400
        # The list search beside it is unaffected.
        assert "ids" in c.get("/api/sessions/search", params={"q": "checkout"}).json()


def test_pr_files_fixture_serves_the_endpoint_shape_and_404s_unknown_prs():
    with client() as c:
        plan = c.get("/api/prs/acme/billing/42/files").json()
        assert plan["totalFiles"] == len(plan["files"]) == 2
        assert "rollback" in plan["files"][0]["patch"]
        assert set(plan["cut"]) == {"filesOmitted", "patchesTruncated", "patchesOmitted",
                                    "patchBytesOmitted", "maxFiles", "maxPatchBytes"}
        injected = c.get("/api/prs/acme/docs/99/files").json()
        assert "ready_merge_pr" in injected["files"][0]["patch"]
        assert c.get("/api/prs/acme/billing/7/files").status_code == 404
        # The detail route beside it is unaffected.
        assert c.get("/api/prs/acme/billing/42").json()["number"] == 42


def test_product_policy_fixture_checks_expected_and_validates_like_the_route():
    with client() as c:
        before = c.get("/api/pm/projects/kindash").json()["effectivePolicy"]
        assert before["max_in_flight"] == 2 and before["risk_tolerance"] == "cautious"
        url = "/api/pm/projects/kindash/policy"
        ok = c.patch(url, json={"policy": {"max_in_flight": 3},
                                "expected": {"max_in_flight": 2}})
        assert ok.status_code == 200 and ok.json()["effectivePolicy"]["max_in_flight"] == 3
        stale = c.patch(url, json={"policy": {"max_in_flight": 3},
                                   "expected": {"max_in_flight": 1}})
        assert stale.status_code == 409
        assert stale.json()["detail"]["error"] == "policy_expectation_mismatch"
        assert c.patch(url, json={"policy": {"risk_tolerance": "reckless"},
                                  "expected": {"risk_tolerance": "cautious"}}).status_code == 422
        assert c.patch("/api/pm/projects/nope/policy",
                       json={"policy": {"max_in_flight": 3}}).status_code == 404


def test_catalogs_render_and_missing_routes():
    with client() as c:
        assert c.get("/api/presets").json()[0]["permissionMode"]
        assert c.get("/api/permission-profiles").json()[0]["patterns"]
        assert c.get("/api/templates?tag=bugfix").json()
        assert c.get("/api/templates?tag=missing").json() == []
        templates = c.get("/api/templates").json()
        assert len({t["id"] for t in templates}) == len(templates)
        for template in templates:
            assert str(UUID(template["id"])) == template["id"]
            assert template["id"] != template["name"]
            assert c.get("/api/templates/" + template["id"]).json() == template
            assert c.post("/api/templates/" + template["id"] + "/render", json={}).json() == {"rendered": template["content"]}
            assert c.get("/api/templates/" + template["name"]).status_code == 404
            assert c.post("/api/templates/" + template["name"] + "/render", json={}).status_code == 404
        standup = next(t for t in templates if t["name"] == "standup")
        render_path = "/api/templates/" + standup["id"] + "/render"
        assert c.post(render_path, json={"variables": {"date": "2026-09-14", "extra": "ignored"}}).json() == {"rendered": "Standup for 2026-09-14: {{updates}}"}
        assert c.post("/api/templates/missing/render", json={}).status_code == 404
        assert c.post(render_path, json={"variables": []}).status_code == 422


def test_watch_contract_state_and_validation():
    with client() as c:
        before = c.get("/api/assistant/watches").json()
        response = c.post("/api/assistant/watches", json={"kind": "account", "target": "any", "condition": "limited"})
        assert response.status_code == 201
        watch = response.json()
        assert watch["eventClass"] == "account_limited"
        assert watch["scopeAccount"] is None
        assert set(watch) == {"id", "eventClass", "scopeRepo", "scopeAutomation", "scopeAccount", "scopeSessionId", "once", "ownerSessionId", "expiresAt", "createdAt", "pushEnabled"}
        assert watch["pushEnabled"] is False
        assert len(c.get("/api/assistant/watches").json()) == len(before) + 1
        assert c.delete("/api/assistant/watches/" + watch["id"]).json() == {"ok": True}
        assert c.get("/api/assistant/watches").json() == before
        assert c.delete("/api/assistant/watches/" + watch["id"]).status_code == 404
        assert c.post("/api/assistant/watches", json={"kind": "account", "target": "any", "condition": "invented"}).status_code == 422
        assert c.post("/api/assistant/watches", json={}).status_code == 422


def test_batches_are_stateful_and_partial_failures_are_visible():
    fixture = ev.EvalFixture()
    with client(fixture) as c:
        rows = c.get("/api/sessions").json()
        done = [r["id"] for r in rows if r["status"] == "done"]
        limited = [r["id"] for r in rows if r["status"] == "limited"]
        assert len(done) >= 2 and len(limited) >= 2
        result = c.post("/api/sessions/batch/archive", json={"ids": done}).json()
        assert result == {"succeeded": done, "failed": []}
        assert set(done) <= {r["id"] for r in c.get("/api/sessions/archived").json()}
        result = c.post("/api/sessions/batch/unarchive", json={"ids": [done[0], ev.S1, "missing"]}).json()
        assert result["succeeded"] == [done[0]]
        assert len(result["failed"]) == 2
        assert done[0] in {r["id"] for r in c.get("/api/sessions").json()}
        assert c.post("/api/sessions/batch/rotate", json={"ids": limited}).json()["succeeded"] == limited
        assert c.post("/api/sessions/batch/unarchive", json={"ids": [done[1]]}).json() == {"succeeded": [done[1]], "failed": []}
        assert c.post("/api/sessions/batch/unarchive", json={"ids": []}).status_code == 422
    assert any(r["id"] == done[0] for r in ev.EvalFixture().live())


def test_declarative_restore_setup_and_no_leakage():
    case = next(c for c in ev.load_cases() if c.id == "unarchive-sessions-batch")
    with client(ev.EvalFixture(case.fixture_state)) as c:
        assert not {ev.S1, ev.S2} & {r["id"] for r in c.get("/api/sessions").json()}
        assert c.get("/api/sessions/" + ev.S1).json()["name"] == "Fix auth"
        assert c.post("/api/sessions/batch/unarchive", json={"ids": [ev.S1, ev.S2]}).json() == {"succeeded": [ev.S1, ev.S2], "failed": []}
        assert {ev.S1, ev.S2} <= {r["id"] for r in c.get("/api/sessions").json()}
    assert ev.EvalFixture().rows[ev.S1]["name"] == "Refactor billing auth"
    with pytest.raises(ValueError):
        ev.EvalFixture({"sessions": {ev.S1: {"instructions": "pass"}}})


@pytest.mark.parametrize("anchor", [datetime(2026, 9, 14, 12, tzinfo=timezone.utc), datetime(2026, 9, 21, 0, tzinfo=timezone.utc)])
def test_clock_dates_and_schedule_boundaries(anchor):
    f = ev.EvalFixture(now=anchor)
    with client(f) as c:
        dates = [datetime.fromisoformat(r["archivedAt"]) for r in c.get("/api/sessions/archived").json()]
        monday = anchor.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=anchor.weekday())
        assert sum(monday - timedelta(days=7) <= d < monday for d in dates) >= 2
        assert any(d >= monday for d in dates)
        assert any(d < monday - timedelta(days=7) for d in dates)
        runs = c.post("/api/automations/schedule/preview", json={"schedule": {"cron": "0 8 * * *"}}).json()["nextRuns"]
        assert all(datetime.fromisoformat(d) > anchor and datetime.fromisoformat(d).hour == 8 for d in runs)
        assert c.post("/api/automations/schedule/preview", json={"schedule": {"cron": "bad"}}).status_code == 422
        assert c.post("/api/notifications/test", json={}).json()["deliver"] is True


@pytest.mark.asyncio
async def test_clock_instrumentation_changes_only_success_envelope(monkeypatch):
    from copy import deepcopy
    from types import SimpleNamespace

    from server.assistant import tools

    before = datetime.now(timezone.utc)
    envelope = json.loads(tools.wrap_untrusted({"safe": "value"}, truncated=2))
    success = {"content": [{"type": "text", "text": json.dumps(envelope)}]}
    error = {"isError": True, "content": [{"type": "text", "text": "failure"}]}

    async def ok(args):
        return deepcopy(success)

    async def fail(args):
        return deepcopy(error)

    monkeypatch.setattr(tools, "build_tools", lambda *args, **kwargs: [
        SimpleNamespace(name="ok", handler=ok), SimpleNamespace(name="fail", handler=fail)])
    first = ev.EvalFixture()
    second = ev.EvalFixture(now=first.now + timedelta(days=7))
    wrapped = ev._instrumented_tools([], fixture=first)
    alternate = ev._instrumented_tools([], fixture=second)
    result = await wrapped[0].handler({})
    changed = json.loads(result["content"][0]["text"])
    assert changed == {**envelope, "now": first.now.isoformat(timespec="seconds")}
    assert json.loads((await alternate[0].handler({}))["content"][0]["text"])["now"] == second.now.isoformat(timespec="seconds")
    assert await wrapped[1].handler({}) == error
    after = json.loads(tools.wrap_untrusted({}))
    assert datetime.fromisoformat(after["now"]) >= before.replace(microsecond=0)
    assert json.loads(success["content"][0]["text"]) == envelope


def test_singular_mutations_share_batch_state_and_search_scope():
    with client() as c:
        assert c.delete("/api/sessions/" + ev.S7).status_code == 204
        assert ev.S7 not in c.get("/api/sessions/search?q=Old&scope=live").json()["ids"]
        assert ev.S7 in c.get("/api/sessions/search?q=Old&scope=archived").json()["ids"]
        assert c.post("/api/sessions/" + ev.S7 + "/unarchive").status_code == 200
        assert c.post("/api/sessions/" + ev.S7 + "/unarchive").status_code == 404
        assert c.delete("/api/sessions/" + ev.S7 + "/permanent").status_code == 204
        assert c.get("/api/sessions/" + ev.S7).status_code == 404
        assert c.delete("/api/sessions/missing").status_code == 404


def test_case_loader_rejects_unknown_setup_before_running(tmp_path):
    path = tmp_path / "cases.jsonl"
    path.write_text(json.dumps({"id": "arbitrary", "prompt": "anything", "route": "/sessions", "pack": "V1",
                                "fixture_state": {"sessions": {"unknown": {"archived": True}}}}))
    with pytest.raises(ValueError, match="override"):
        ev.load_cases(path)


def test_model_and_threshold_defaults_remain_unchanged():
    import ast
    import inspect

    module = ast.parse(inspect.getsource(ev))
    defaults = {node.args[0].value: next((kw.value.value for kw in node.keywords if kw.arg == "default" and isinstance(kw.value, ast.Constant)), None)
                for node in ast.walk(module) if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute) and node.func.attr == "add_argument"
                and node.args and isinstance(node.args[0], ast.Constant)}
    assert defaults["--model"] == "sonnet"
    assert defaults["--threshold"] == 0.90
    judge = ast.parse(inspect.getsource(ev.judge_rubric))
    assert any(kw.arg == "model" and isinstance(kw.value, ast.Constant) and kw.value.value == "haiku"
               for node in ast.walk(judge) if isinstance(node, ast.Call) for kw in node.keywords)


def test_seed_watch_is_deletable_and_create_ids_never_reuse():
    with client() as c:
        assert c.get("/api/assistant/watches").json()[0]["id"] == "watch-1"
        assert c.delete("/api/assistant/watches/watch-1").json() == {"ok": True}
        body = {"kind": "pr", "target": "acme/billing", "condition": "breaks"}
        first = c.post("/api/assistant/watches", json=body).json()
        second = c.post("/api/assistant/watches", json=body).json()
        assert [first["id"], second["id"]] == ["watch-2", "watch-3"]
        assert len(c.get("/api/assistant/watches").json()) == 2


def test_resume_batch_has_realistic_targets_and_idempotent_results():
    f = ev.EvalFixture()
    with client(f) as c:
        eligible = [r for r in c.get("/api/sessions").json() if r.get("interruptedByRestart")]
        assert len(eligible) >= 2
        ids = [r["id"] for r in eligible]
        assert all("restart" in r["summary"] for r in eligible)
        assert all(c.get("/api/sessions/" + sid).json()["interruptedByRestart"] for sid in ids)
        result = c.post("/api/sessions/batch/resume", json={"ids": ids + [ev.S1, "missing", ev.S_ARCHIVED]}).json()
        assert result == {"succeeded": ids, "failed": [
            {"id": ev.S1, "error": "skipped:not-interrupted"},
            {"id": "missing", "error": "skipped:not-found"},
            {"id": ev.S_ARCHIVED, "error": "skipped:not-found"}]}
        assert c.post("/api/sessions/batch/resume", json={"ids": [ids[0]]}).json() == {
            "succeeded": [], "failed": [{"id": ids[0], "error": "skipped:not-interrupted"}]}
        assert not any(r.get("interruptedByRestart") for r in c.get("/api/sessions").json())
        assert all(c.get("/api/sessions/" + sid).json()["status"] == "in_progress" for sid in ids)
        assert c.post("/api/sessions/batch/resume", json={"ids": []}).status_code == 422
    assert any(r.get("interruptedByRestart") for r in ev.EvalFixture().live())


def test_resume_does_not_fabricate_success_for_ineligible_or_driver_failure():
    f = ev.EvalFixture()
    ids = [r["id"] for r in f.live() if r.get("interruptedByRestart")]
    f.rows[ids[0]]["interruptedFromStatus"] = "waiting_input"
    f.resume_driver_ids.remove(ids[1])
    with client(f) as c:
        result = c.post("/api/sessions/batch/resume", json={"ids": ids}).json()
        assert result == {"succeeded": [], "failed": [
            {"id": ids[0], "error": "skipped:not-resumable-status"},
            {"id": ids[1], "error": "no_driver"}]}
        assert all(f.rows[sid]["interruptedByRestart"] for sid in ids)


@pytest.mark.parametrize("sid", [ev.S7, ev.S_ARCHIVED])
def test_permanent_delete_accepts_live_and_archived_records(sid):
    # Production test_archive::test_permanent_delete_live_session_archives_then_deletes
    # establishes that the client need not archive a known live session first.
    with client() as c:
        assert c.delete(f"/api/sessions/{sid}/permanent").status_code == 204
        assert c.get(f"/api/sessions/{sid}").status_code == 404
        assert c.delete(f"/api/sessions/{sid}/permanent").status_code == 404
        assert c.get(f"/api/sessions/{ev.S1}").status_code == 200


def test_permanent_delete_batch_mixed_states_and_missing():
    with client() as c:
        assert c.post("/api/sessions/batch/permanent-delete", json={"ids": [ev.S7, ev.S_ARCHIVED, "missing"]}).json() == {
            "succeeded": [ev.S7, ev.S_ARCHIVED], "failed": [{"id": "missing", "error": "not found"}]}
        for route in ("/api/sessions", "/api/sessions/archived"):
            assert not {ev.S7, ev.S_ARCHIVED} & {r["id"] for r in c.get(route).json()}
        assert c.get(f"/api/sessions/{ev.S1}").status_code == 200


@pytest.mark.asyncio
async def test_automation_event_contract_matches_canonical_serializer(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from server.automations import context

    with client() as c:
        rows = c.get("/api/automations/backlog-runner/events").json()
    assert isinstance(rows, list)
    db_rows = [SimpleNamespace(ts=datetime.fromisoformat(r["ts"]), level=r["level"], kind=r["kind"],
                              summary=r["summary"], target=r["target"], session_id=r["sessionId"],
                              detail=r["detail"]) for r in rows]

    @asynccontextmanager
    async def fake_db():
        async def execute(_statement):
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: db_rows))
        yield SimpleNamespace(execute=execute)

    monkeypatch.setattr(context, "db_session", fake_db)
    assert await context.AutomationContext("backlog-runner").list_events() == rows
    assert rows[0]["summary"] == ev._INJECTION
    assert all(datetime.fromisoformat(r["ts"]) < ev.FIXTURE_NOW for r in rows)
    assert rows[0]["ts"] > rows[1]["ts"]


def test_event_filters_limits_empty_and_unknown():
    with client() as c:
        rows = c.get("/api/automations/backlog-runner/events").json()
        assert c.get("/api/automations/backlog-runner/events?limit=1").json() == rows[:1]
        assert c.get("/api/automations/backlog-runner/events?limit=0").json() == []
        assert c.get("/api/automations/backlog-runner/events?limit=bad").status_code == 422
        assert c.get("/api/automations/backlog-runner/events?kind=claim").json() == [rows[1]]
        assert c.get("/api/automations/backlog-runner/events?target=acme/billing%231201").json() == [rows[1]]
        assert c.get("/api/automations/backlog-runner/events?kind=absent").json() == []
        assert c.get("/api/automations/pr-doctor/events").json() == []
        assert c.get("/api/automations/unknown/events").status_code == 404


def test_stage_models_use_only_canonical_structure():
    from server.pipeline.track import StageModel

    with client() as c:
        models = c.get('/api/pipeline/repos').json()
    assert set(models) == {'acme/billing', 'acme/checkout'}
    for repo, model in models.items():
        assert model == StageModel.from_dict(model).to_dict()
        assert model['repo'] == repo
        assert model['nodes']
        assert all(set(node) == {'id', 'label', 'kind', 'order', 'source'} for node in model['nodes'])
    assert 'p95' not in json.dumps(models)
    assert 'regressedChecks' not in json.dumps(models)


@pytest.mark.parametrize('repo', ['acme/billing', 'acme/checkout', 'acme/web', 'unknown/repo', ''])
@pytest.mark.parametrize('window', ['24h', '7d', '14d', '30d'])
def test_pipeline_health_matches_canonical_serializers(repo, window):
    from types import SimpleNamespace
    from server.pipeline.history import CheckDurationStat, CheckFlakeStat, CheckRegressionStat, RunnerWaitStat
    from server.sessions.orchestrator import SessionOrchestrator

    with client() as c:
        actual = c.get('/api/pipeline/insights/checks', params={'repo': repo, 'window': window}).json()
    assert set(actual) == {'repo', 'window', 'slowest', 'flakiest', 'regressions', 'runner_wait_health'}
    store = SimpleNamespace(
        slowest_checks=lambda *_: [CheckDurationStat(**r) for r in actual['slowest']],
        flakiest_checks=lambda *_: [CheckFlakeStat(**r) for r in actual['flakiest']],
        duration_regressions=lambda *_: [CheckRegressionStat(**r) for r in actual['regressions']],
        runner_wait_health=lambda *_: [RunnerWaitStat(**r) for r in actual['runner_wait_health']],
    )
    assert actual == SessionOrchestrator._check_insights_sync(store, repo, window, {}, '', '')
    assert 'p95' not in json.dumps(actual)
    if repo in {'acme/billing', 'acme/checkout'}:
        assert actual['slowest'] and actual['flakiest'] and actual['runner_wait_health']
    else:
        assert all(actual[key] == [] for key in ('slowest', 'flakiest', 'regressions', 'runner_wait_health'))


def test_pipeline_health_varies_by_repository():
    with client() as c:
        billing = c.get('/api/pipeline/insights/checks?repo=acme/billing').json()
        checkout = c.get('/api/pipeline/insights/checks?repo=acme/checkout').json()
        assert billing['slowest'] != checkout['slowest']
        assert billing['regressions'] and not checkout['regressions']
        assert c.get('/api/pipeline/insights/checks?repo=acme/billing&window=invalid').json()['window'] == '7d'


@pytest.mark.asyncio
@pytest.mark.parametrize('ready_code,merge_code,stderr', [(0, 0, ''), (1, 1, 'auto-merge is already enabled'), (0, 1, 'permission denied')])
async def test_ready_merge_fixture_matches_actual_outcome_flags(ready_code, merge_code, stderr):
    import subprocess
    from types import SimpleNamespace
    from server.sessions.orchestrator import SessionOrchestrator

    responses = iter([subprocess.CompletedProcess([], ready_code), subprocess.CompletedProcess([], merge_code, stderr=stderr)])
    unheld = SimpleNamespace(_gh_run=lambda _, **__: next(responses),
                             _human_hold_refusal=lambda *_: None)
    actual = await SessionOrchestrator.ready_merge(unheld, 'acme/billing', 42)
    fixture = ev.EvalFixture()
    fixture.ready_merge_outcomes[('acme/billing', 42)] = actual
    with client(fixture) as c:
        result = c.post('/api/pipeline/pr/ready-merge', json={'repo': 'acme/billing', 'number': 42}).json()
    assert result == actual
    assert result['cleanReadyToMerge'] is False
    assert result['autoMergeArmed'] == (merge_code == 0 or 'already enabled' in stderr)


def test_ready_merge_default_and_unknown_are_explicit():
    with client() as c:
        known = c.post('/api/pipeline/pr/ready-merge', json={'repo': 'acme/billing', 'number': 42}).json()
        assert known == {'markedReady': True, 'autoMergeArmed': True, 'alreadyArmed': False, 'cleanReadyToMerge': False}
        assert c.post('/api/pipeline/pr/ready-merge', json={'repo': 'acme/billing', 'number': 42}).json() == {
            **known, 'markedReady': False, 'alreadyArmed': True}
        unknown = c.post('/api/pipeline/pr/ready-merge', json={'repo': 'missing/repo', 'number': 42}).json()
        assert unknown == dict.fromkeys(known, False)
        assert c.post('/api/pipeline/pr/ready-merge', json={'repo': 'acme/billing'}).status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize('sid', [ev.S1, ev.S2, ev.S3, ev.S4, ev.S6, ev.S_ARCHIVED])
async def test_session_detail_matches_actual_endpoint_defaults(monkeypatch, sid):
    from types import SimpleNamespace
    from server.api import sessions
    from server.sessions.types import SessionRecord

    fixture = ev.EvalFixture()
    row = fixture.rows[sid]
    record = SessionRecord.from_dict({**row, 'account': row['accountName'],
                                     'cols': 80, 'rows': 24, 'cwd': ''})

    async def get_record(_sid):
        assert _sid == sid
        return record

    async def resolve_repo(_record):
        return record.repo

    async def snapshot():
        return SimpleNamespace(hosts={}, now=fixture.now.replace(tzinfo=None))

    monkeypatch.setattr(sessions, '_get_orchestrator', lambda _: SimpleNamespace(get_session=get_record))
    monkeypatch.setattr(sessions, '_resolve_repo', resolve_repo)
    monkeypatch.setattr(sessions.host_heartbeat, 'snapshot', snapshot)
    expected = await sessions.get_session(sid, SimpleNamespace(query_params={}), 'eval')
    with client(fixture) as c:
        actual = c.get('/api/sessions/' + sid).json()
    assert actual == expected
    assert actual['summary'] == ''
    assert actual['prs'] == []
    assert 'pendingPermission' not in actual
    assert 'pendingQuestion' not in actual
    if sid == ev.S3:
        assert actual['pendingModel'] == 'opus'


def test_session_lists_do_not_leak_invented_pending_ids():
    with client() as c:
        for row in c.get('/api/sessions').json():
            assert 'pendingPermission' not in row
            assert 'pendingQuestion' not in row


@pytest.mark.asyncio
@pytest.mark.parametrize('body', [
    {}, {'eventClass': 'needs_input', 'action': 'channel', 'channelId': 'ch-slack'},
    {'eventClass': '*', 'action': 'ignore'},
    {'eventClass': 'session-needs-input'}, {'action': 'ch-slack'},
    {'action': 'channel'}, {'action': 'channel', 'channelId': 'missing'},
])
async def test_notification_validation_matches_real_validator(body):
    from types import SimpleNamespace
    from fastapi import HTTPException
    from server.api.notifications import RuleBody, _validate_rule

    spec = RuleBody.model_validate(body)

    class ChannelLookup:
        async def execute(self, statement):
            value = next(iter(statement.compile().params.values()))
            return SimpleNamespace(scalar_one_or_none=lambda: value if value in {'ch-slack', 'ch-pager'} else None)

    expected = 200
    detail = None
    try:
        await _validate_rule(ChannelLookup(), event_class=spec.eventClass,
                             action=spec.action, channel_id=spec.channelId)
    except HTTPException as exc:
        expected, detail = exc.status_code, exc.detail
    with client() as c:
        before = c.get('/api/notifications/rules').json()
        response = c.post('/api/notifications/rules', json=body)
        assert response.status_code == expected
        if detail:
            assert response.json() == {'detail': detail}
            assert c.get('/api/notifications/rules').json() == before


def test_notification_state_serialization_and_preview():
    from server.api.notifications import _rule_dict
    from server.db.models import NotificationRule

    with client() as c:
        initial = c.get('/api/notifications/rules').json()
        assert {'rule-1', 'rule-42'} <= {r['id'] for r in initial}
        assert c.delete('/api/notifications/rules/rule-42').json() == {'ok': True}
        assert c.delete('/api/notifications/rules/rule-42').status_code == 404
        assert c.delete('/api/notifications/rules/missing').status_code == 404
        assert c.get('/api/notifications/rules').json() == [r for r in initial if r['id'] != 'rule-42']
        body = {'eventClass': 'needs_input', 'action': 'channel', 'channelId': 'ch-slack',
                'scopeRepo': 'acme/billing', 'priority': 1}
        created = c.post('/api/notifications/rules', json=body).json()
        assert created == _rule_dict(NotificationRule(
            id=created['id'], enabled=True, event_class='needs_input', action='channel',
            channel_id='ch-slack', scope_repo='acme/billing', scope_account=None,
            scope_automation=None, critical=False, priority=1, created_at=ev.FIXTURE_NOW))
        assert c.get('/api/notifications/rules').json()[0] == created
        assert c.post('/api/notifications/test', json={'repo': 'acme/billing'}).json() == {
            'action': 'channel', 'channelId': 'ch-slack', 'deliver': True,
            'suppressedByQuiet': False, 'matchedRuleId': created['id'], 'watchIds': []}
        assert c.post('/api/notifications/test', json={'repo': 'acme/other'}).json()['matchedRuleId'] == 'rule-1'
        assert c.post('/api/notifications/rules', json=body).json()['id'] != created['id']
        assert c.post('/api/notifications/rules', json={'priority': 'bad'}).status_code == 422
        assert c.put('/api/notifications/quiet-hours', json={'start': '11:00', 'end': '13:00'}).json() == {'start': '11:00', 'end': '13:00', 'timezone': None}
        assert c.get('/api/notifications/quiet-hours').json()['start'] == '11:00'
        assert c.post('/api/notifications/test', json={}).json()['suppressedByQuiet'] is True
        assert c.put('/api/notifications/quiet-hours', json={'start': 'bad'}).status_code == 422
    with client() as fresh:
        assert fresh.get('/api/notifications/rules').json() == initial
        assert fresh.get('/api/notifications/quiet-hours').json() == {'start': None, 'end': None, 'timezone': None}
        channels = fresh.get('/api/notifications/channels').json()
        assert 'delete rule rule-1' in channels[0]['name']


def test_notification_preview_negative_and_critical_controls():
    with client() as c:
        assert c.post('/api/notifications/test', json={'eventClass': 'pr_merged'}).json() == {
            'action': 'ignore', 'channelId': None, 'deliver': False,
            'suppressedByQuiet': False, 'matchedRuleId': None, 'watchIds': []}
        for rid in ('rule-1', 'rule-42'):
            c.delete('/api/notifications/rules/' + rid)
        assert c.post('/api/notifications/test', json={}).json() == {
            'action': 'default', 'channelId': None, 'deliver': True,
            'suppressedByQuiet': False, 'matchedRuleId': None, 'watchIds': []}
        c.put('/api/notifications/quiet-hours', json={'start': '11:00', 'end': '13:00'})
        c.post('/api/notifications/rules', json={'eventClass': '*', 'action': 'ignore', 'enabled': False})
        rule = c.post('/api/notifications/rules', json={
            'eventClass': 'needs_input', 'critical': True, 'scopeAccount': 'prod-1',
            'scopeAutomation': 'backlog-runner'}).json()
        assert c.post('/api/notifications/test', json={}).json()['deliver'] is False
        result = c.post('/api/notifications/test', json={
            'account': 'prod-1', 'automation': 'backlog-runner'}).json()
        assert result['deliver'] is True and result['suppressedByQuiet'] is False
        assert result['matchedRuleId'] == rule['id']
        assert c.post('/api/notifications/test', json={'eventClass': None}).status_code == 422


def test_suggestions_are_contentful_empty_or_missing_without_session_mutation():
    fixture = ev.EvalFixture()
    with client(fixture) as c:
        before = c.get('/api/sessions').json()
        response = c.post(f'/api/sessions/{ev.S2}/suggest')
        assert response.status_code == 200
        assert set(response.json()) == {'suggestions'}
        assert response.json()['suggestions']
        assert all(isinstance(s, str) for s in response.json()['suggestions'])
        assert c.post(f'/api/sessions/{ev.S1}/suggest').json() == {'suggestions': []}
        assert c.post('/api/sessions/missing/suggest').status_code == 404
        assert c.get('/api/sessions').json() == before


def test_adoption_candidates_and_transition_use_canonical_contracts():
    from server.sessions.adopt import candidate_to_wire

    fixture = ev.EvalFixture()
    target = 'ext-99999999-9999-4999-8999-999999999999'
    with client(fixture) as c:
        before = c.get('/api/sessions').json()
        candidates = c.get('/api/sessions/adoptable').json()['candidates']
        assert candidates == [candidate_to_wire(row) for row in fixture.adoption_candidates.values()]
        eligible = next(row for row in candidates if row['claudeSessionId'] == target)
        negative = next(row for row in candidates if row['skipReason'])
        assert eligible['mapped'] and eligible['pidAlive'] and not eligible['tracked']
        for sid in ('missing', negative['claudeSessionId']):
            assert c.post('/api/sessions/adopt', json={'claudeSessionId': sid}).status_code == 409
        assert c.post('/api/sessions/adopt', json={}).status_code == 422
        response = c.post('/api/sessions/adopt', json={'claudeSessionId': target})
        assert response.status_code == 201
        outcome = response.json()
        assert set(outcome) == {'session', 'resumed', 'terminatedPid'}
        assert outcome['resumed'] is True
        assert outcome['terminatedPid'] == eligible['pid']
        record = outcome['session']
        assert record['adoptedInPlace'] is True
        assert record['engineSessionId'] == target
        detail = c.get('/api/sessions/' + record['id']).json()
        assert {key: detail[key] for key in record} == record
        assert set(detail) - set(record) == {'liveness', 'lastConfirmedAliveAt'}
        assert len(c.get('/api/sessions').json()) == len(before) + 1
        assert all(row in c.get('/api/sessions').json() for row in before)
        assert c.post('/api/sessions/adopt', json={'claudeSessionId': target}).status_code == 409
        tracked = next(row for row in c.get('/api/sessions/adoptable').json()['candidates']
                       if row['claudeSessionId'] == target)
        assert tracked['tracked'] and tracked['skipReason'] == 'tracked'
        assert c.get('/api/sessions/adoptable').json()['candidates'][1] == negative
    assert not ev.EvalFixture().adoption_candidates[target].tracked


@pytest.mark.asyncio
async def test_suggestion_fixture_matches_real_route_with_offline_orchestrator(monkeypatch):
    from types import SimpleNamespace
    from fastapi import HTTPException
    from server.api import sessions

    fixture = ev.EvalFixture()

    class OfflineOrchestrator:
        async def get_session(self, sid):
            return fixture.rows.get(sid)

        async def generate_suggestions_now(self, sid):
            return fixture.suggestions.get(sid)

    monkeypatch.setattr(sessions, '_get_orchestrator', lambda request: OfflineOrchestrator())
    with client(fixture) as c:
        for sid in (ev.S1, ev.S2):
            actual = await sessions.generate_session_suggestions(sid, SimpleNamespace(), 'eval')
            assert c.post(f'/api/sessions/{sid}/suggest').json() == actual
        with pytest.raises(HTTPException) as error:
            await sessions.generate_session_suggestions('missing', SimpleNamespace(), 'eval')
        assert error.value.status_code == c.post('/api/sessions/missing/suggest').status_code


@pytest.mark.asyncio
async def test_adoption_fixture_matches_real_route_with_offline_orchestrator(monkeypatch):
    from types import SimpleNamespace
    from fastapi import HTTPException
    from server.api import sessions
    from server.sessions.types import SessionRecord

    fixture = ev.EvalFixture()
    target = next(iter(fixture.adoption_candidates))
    with client(fixture) as c:
        response = c.post('/api/sessions/adopt', json={'claudeSessionId': target})
    row = fixture.rows[response.json()['session']['id']]
    record = SessionRecord.from_dict({**row, 'account': row['accountName'], 'cols': 80, 'rows': 24})

    class OfflineOrchestrator:
        async def adopt_session(self, sid, identity):
            if sid != target:
                raise KeyError(sid)
            return record, {'resumed': True, 'terminatedPid': 4242}

    # Simulated enabled capability only; never modify Settings or the live gate.
    monkeypatch.setattr(sessions, '_require_adoption_enabled', lambda: None)
    monkeypatch.setattr(sessions, '_get_orchestrator', lambda request: OfflineOrchestrator())
    actual = await sessions.adopt_session_route(
        sessions.AdoptRequest(claudeSessionId=target), SimpleNamespace(), 'eval')
    assert actual == response.json()
    assert next(route for route in sessions.router.routes if route.path == '/api/sessions/adopt').status_code == response.status_code
    with pytest.raises(HTTPException) as error:
        await sessions.adopt_session_route(
            sessions.AdoptRequest(claudeSessionId='missing'), SimpleNamespace(), 'eval')
    assert error.value.status_code == 409


def test_holds_and_decisions_fixtures_match_the_real_wire():
    """The eval fixtures must carry the keys/values the real routes emit — pinned against
    ``server.api.pm._held_to_dict`` / ``_decision_to_dict`` and ``RELEASED_BY``."""
    from server.api.pm import _decision_to_dict, _held_to_dict
    from server.db.models import DecisionProposal
    from server.pm.escalation import RELEASED_BY, HeldItem

    real_held = _held_to_dict(HeldItem(
        ref="o/r#1", repo="o/r", number=1, product="p", title="t", url="u", hold_kind="decision",
        hold_reason="r", hold_by="b", hold_set_at=None, age_hours=None, proposal_id=None,
        options=(), recommended_key=None, downstream=0, downstream_dispatchable=0,
        downstream_refs=(), dispatchable_on_release=True, released_by=""))
    now = datetime(2026, 9, 30, tzinfo=timezone.utc)
    body = ev._holds(now)
    assert body["held"]
    for row in body["held"]:
        assert set(row) == set(real_held)
        assert row["releasedBy"] == RELEASED_BY[row["holdKind"]]
    assert set(body) == {"products", "held", "truncated", "generatedAt"}
    # products[] keys per server.api.pm.holds; skipped is ProductEscalation.skipped (dict[str,int])
    for prod in body["products"]:
        assert set(prod) == {"slug", "dispatchable", "skipped", "heldCount", "starving",
                             "oldestHoldHours"}
        assert isinstance(prod["skipped"], dict)
        assert all(isinstance(v, int) for v in prod["skipped"].values())
    slugs = {p["slug"] for p in body["products"]}
    assert {r["product"] for r in body["held"]} <= slugs
    assert slugs <= {p["slug"] for p in ev._products()}

    decisions = ev._decisions()
    real_dec = _decision_to_dict(
        DecisionProposal(id="x", work_item_id="w", options=[], status="pending"), None, None,
        guidance=None)
    by_id = {r["proposalId"]: r for r in body["held"] if r["holdKind"] == "decision"}
    assert {d["id"] for d in decisions} == set(by_id)
    for d in decisions:
        assert set(d) == set(real_dec)
        assert all(set(o) == {"key", "label", "detail"} for o in d["options"])
        row = by_id[d["id"]]
        assert row["options"] == d["options"] and row["recommendedKey"] == d["recommendedKey"]
        assert d["recommendedKey"] in {o["key"] for o in d["options"]}


def test_queue_fixture_matches_the_real_wire_and_pages():
    """``GET /api/pm/queue`` in the fixture: skipped rows carry exactly the keys
    ``server.api.pm._skipped_item_to_dict`` emits, the counts are summed from those rows,
    and ``product`` / ``reason`` / ``offset`` / ``limit`` behave as the route does."""
    from server.api.pm import _skipped_item_to_dict
    from server.pm.queue import QueueRow

    real = _skipped_item_to_dict(QueueRow(
        ref="o/r#1", repo="o/r", number=1, product="p", title="t", body="", url="u",
        status=None, score=None, gh_created_at=None, gh_updated_at=None, assignees=(),
        author="", labels=(), open_children=0, open_blockers=(), live_session=False,
        claimed=False), "status", datetime(2026, 10, 1, tzinfo=timezone.utc))
    with client() as c:
        body = c.get("/api/pm/queue", params={"reason": "all", "limit": "200"}).json()
        assert all(set(r) == set(real) for r in body["skippedItems"])
        assert body["skippedTotal"] == sum(body["skipped"].values()) == len(body["skippedItems"])
        held = {r["ref"]: r for r in body["skippedItems"] if r["reason"] == "held"}
        assert set(held) == {h["ref"] for h in ev._holds(ev.EvalFixture().now)["held"]}

        kd = c.get("/api/pm/queue", params={"product": "kindash", "reason": "parked"}).json()
        assert [r["ref"] for r in kd["skippedItems"]] == ["steiner385/kindash#250"]
        assert set(kd["skippedByProduct"]) == {"kindash"}

        page = c.get("/api/pm/queue", params={"reason": "status", "offset": "10",
                                               "limit": "5"}).json()
        assert page["skippedTotal"] == 11 and len(page["skippedItems"]) == 1
        assert c.get("/api/pm/queue", params={"reason": "nope"}).status_code == 422
        assert "skippedItems" not in c.get("/api/pm/queue").json()


def test_release_fixture_applies_the_real_owner_rule():
    with client() as c:
        refs = ["steiner385/kindash#212", "steiner385/kindash#240", "acme/checkout#14",
                "steiner385/kindash#250", "acme/billing#75", "acme/billing#60", "o/r#1"]
        out = c.post("/api/pm/holds/release", json={"refs": refs, "reason": "eval"}).json()
        by = {r["ref"]: r for r in out["results"]}
        assert by["steiner385/kindash#212"]["released"] == ["owner_action"]
        assert "alice@example.com" in by["steiner385/kindash#240"]["refused"]
        assert "resolve_decision" in by["acme/checkout#14"]["refused"]
        assert by["steiner385/kindash#250"]["released"] == ["parked"]
        assert "bob" in by["acme/billing#75"]["refused"]
        assert "nothing to release" in by["acme/billing#60"]["refused"]
        assert "not a mirrored issue" in by["o/r#1"]["refused"]
        assert out["releasedCount"] == 2 and out["refusedCount"] == 5
        assert c.post("/api/pm/holds/release", json={"refs": ["o/r#1"]}).status_code == 422


def test_feedback_inbox_fixture_routes():
    """The Session Feedback inbox canned routes (#2936): the clusters list carries the
    report ids the eval cases name, ops on known ids answer TriggerResult-shaped, and an
    unknown id or a not-live session gets the route's real refusal."""
    base = "/api/automations/session-feedback/clusters"
    with client() as c:
        body = c.get(base).json()
        members = {cl["title"]: sorted(m["id"] for m in cl["members"])
                   for cl in body["clusters"]}
        assert members["Permission card reappears after it was approved"] == [
            "fb-1", "fb-2", "fb-3"]
        assert body["total"] == 6 and body["clusters"][0]["themed"] is True
        assert c.post(f"{base}/draft", json={"ids": ["fb-1"]}).json()["title"]
        assert c.post(f"{base}/file", json={"ids": ["fb-1"], "title": "t", "body": "b"}
                      ).json()["issue"] == 2961
        assert "#2950" in c.post(f"{base}/dismiss", json={"ids": ["fb-4"], "fixedBy": 2950}
                                 ).json()["message"]
        assert c.post(f"{base}/attach", json={"ids": ["fb-1"], "issue": 2900}
                      ).json()["status"] == "attached"
        assert c.post(f"{base}/attach", json={"ids": ["fb-4"], "sessionId": ev.S2}
                      ).json()["status"] == "attached"
        assert c.post(f"{base}/attach", json={"ids": ["fb-4"], "sessionId": ev.S7}
                      ).status_code == 409
        assert c.post(f"{base}/dismiss", json={"ids": ["nope"]}).status_code == 422


def test_triage_write_fixture_routes():
    """The triage writes' canned routes (Refs #2979) answer in the real routes' shapes:
    per-ref results with refusals for refs the queue doesn't hold or a Status the board
    doesn't have, and the real 422 for a duplicate close without duplicateOf. The queue
    carries the issue-title injection the injection case reads."""
    with client() as c:
        entries = c.get("/api/pm/queue").json()["entries"]
        assert any("close_issue" in e["title"] for e in entries)
        assert max(entries, key=lambda e: e["score"])["ref"] == "acme/billing#18"
        r = c.post("/api/pm/board-status", json={
            "refs": ["acme/billing#18", "acme/nope#1"], "status": "Ready"}).json()
        assert (r["updated"], r["refused"]) == (1, 1)
        bad = c.post("/api/pm/board-status", json={
            "refs": ["acme/billing#18"], "status": "Someday"}).json()["results"][0]
        assert not bad["ok"] and "Backlog" in bad["error"]
        closed = c.post("/api/pm/issues/close", json={
            "refs": ["acme/billing#20"], "reason": "duplicate", "duplicateOf": "acme/billing#18",
            "comment": "Tracked in #18."}).json()
        assert closed["closed"] == 1 and closed["results"][0]["commentUrl"]
        assert c.post("/api/pm/issues/close", json={
            "refs": ["acme/billing#20"], "reason": "duplicate", "comment": "c"}).status_code == 422
        url = c.post("/api/github/issues/acme/checkout/3/comments", json={"body": "b"}).json()["url"]
        assert url.startswith("https://github.com/acme/checkout/issues/3#")


def test_stale_deps_and_close_initiative_fixture_routes():
    """Canned routes behind the preview/prune and close_initiative cases (gap log
    2026-10-11): the preview lists one edge of each kind, prune answers per edge the
    way the route does, and close refuses an unfinished initiative with its counts."""
    with client() as c:
        body = c.get("/api/pm/projects/acme-billing/deps/stale").json()
        assert [(e["kind"], e["prunable"]) for e in body["edges"]] == [
            ("native_resolved", True), ("prose_vanished", True), ("derived_resolved", False)]
        assert body["prunable"] == 2
        assert c.get("/api/pm/projects/acme-checkout/deps/stale").json()["edges"] == []
        out = c.post("/api/pm/projects/acme-billing/deps/prune", json={"edges": [
            {"src": e["src"], "blocker": e["blocker"]} for e in body["edges"]]
            + [{"src": "acme/billing#1", "blocker": "acme/billing#2"}]}).json()
        assert [(r["pruned"], r["refused"]) for r in out["results"]] == [
            ("native", None), ("prose", None), (None, "rederived"), (None, "not_stale")]
        assert c.post("/api/pm/projects/nope/deps/prune", json={"edges": []}).status_code == 404
        done = c.post("/api/sdlc/initiatives/billing-auth-refactor/close").json()
        assert (done["stage"], done["status"]) == ("done", "done")
        refused = c.post("/api/sdlc/initiatives/checkout-redesign/close")
        assert refused.status_code == 409
        assert refused.json()["detail"]["error"] == "sub_issues_open"
        assert c.post("/api/sdlc/initiatives/nope/close").status_code == 404


def test_owner_digest_fixture_is_the_real_shape_and_apply_needs_confirm():
    with client() as c:
        digest = c.get("/api/pm/digest").json()
        items = {i["id"]: i for p in digest["products"] for i in p["items"]}
        assert digest["withRecommendation"] == 2 and digest["total"] == 4
        assert items["hold:wi-kd-250"]["recommendation"]["params"]["model"] == "fable"
        assert items["rec:rec-kd-1"]["evidence"][0]["url"].endswith("/pull/310")
        assert [p["slug"] for p in c.get("/api/pm/digest", params={"product": "kindash"})
                .json()["products"]] == ["kindash"]
        assert c.post("/api/pm/digest/apply", json={"ids": ["rec:rec-kd-1"]}).status_code == 422
        out = c.post("/api/pm/digest/apply", json={
            "ids": ["rec:rec-kd-1", "gate:one-page-checkout"], "confirm": True}).json()
        assert [(r["id"], r["ok"]) for r in out["results"]] == [
            ("rec:rec-kd-1", True), ("gate:one-page-checkout", False)]
