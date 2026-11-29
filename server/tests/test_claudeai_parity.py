"""Account parity matrix and /api/library/parity (account parity, Task 4)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from server.app import create_app
from server.api import library
from server.claudeai import lifted
from server.claudeai.connectors import AccountConnectors, Connector
from server.claudeai.lifted import LiftRecord
from server.claudeai.parity import build_parity

IDENTITY_HEADERS = {"Tailscale-User-Login": "libtest@example.com"}


def _conn(key="dir:gmail", name="Gmail", eligible=True) -> Connector:
    return Connector(key=key, id="x", display_name=name, url="https://u/mcp?token=SECRET",
                     directory_entry_id=None, eligible=eligible)


def _inv(account, *conns, state="ok") -> AccountConnectors:
    return AccountConnectors(account=account, state=state, connectors=tuple(conns))


def _cells(rows, kind="connector"):
    return {r.key: r.cells for r in rows if r.kind == kind}


def test_union_marks_missing():
    rows = build_parity([_inv("a", _conn()), _inv("b", _conn("dir:x", "X"), _conn(eligible=False))],
                        {}, set(), {}, ["a", "b"])
    cells = _cells(rows)
    assert cells["dir:gmail"] == {"a": "present", "b": "not_eligible"}
    assert cells["dir:x"] == {"a": "missing", "b": "present"}
    assert {r.identity for r in rows} == {"per_account"}
    assert {r.key: r.label for r in rows}["dir:gmail"] == "Gmail"


def test_lifted_with_login_is_shared_present():
    lf = {"dir:gmail": LiftRecord("dir:gmail", "gmail", "t")}
    rows = build_parity([_inv("a", _conn()), _inv("b")], lf, {"gmail"}, {}, ["a", "b"])
    assert rows[0].identity == "shared"
    assert rows[0].cells == {"a": "present", "b": "present"}


def test_lifted_pending_when_record_but_not_signed_in():
    lf = {"dir:gmail": LiftRecord("dir:gmail", "gmail", "t")}
    rows = build_parity([_inv("a", _conn()), _inv("b")], lf, set(), {}, ["a", "b"])
    assert rows[0].identity == "lifted_pending"
    assert rows[0].server_name == "gmail"
    assert rows[0].cells == {"a": "present", "b": "missing"}


def test_server_name_only_set_for_lifted_pending():
    lf = {"dir:gmail": LiftRecord("dir:gmail", "gmail", "t")}
    shared = build_parity([_inv("a", _conn())], lf, {"gmail"}, {}, ["a"])
    plain = build_parity([_inv("a", _conn())], {}, set(), {}, ["a"])
    assert shared[0].server_name is None and plain[0].server_name is None


def test_relogin_column_propagates():
    rows = build_parity([_inv("a", _conn()), _inv("b", state="needs_relogin"),
                         _inv("c", state="unknown")], {}, set(), {}, ["a", "b", "c"])
    assert rows[0].cells == {"a": "present", "b": "needs_relogin", "c": "unknown"}


def test_private_skills_cell():
    rows = build_parity([], {}, set(), {"b": {"skills"}}, ["a", "b"], skills=["s"], agents=["g"])
    by = {r.kind: r.cells for r in rows}
    assert by["skill"] == {"a": "present", "b": "private_copy"}
    assert by["agent"] == {"a": "present", "b": "present"}


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_db):
    base = tmp_path / "shared"
    (base / "skills" / "alpha").mkdir(parents=True)
    (base / "skills" / "alpha" / "SKILL.md").write_text("---\ndescription: d\n---\n")
    (base / "agents").mkdir()
    (base / "agents" / "reviewer.md").write_text("x")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(base))
    monkeypatch.setenv("VIBERPIT_HOME", str(tmp_path / "home"))
    (tmp_path / "home" / "store").mkdir(parents=True)
    (base / "settings.json").write_text(json.dumps({}))
    with TestClient(create_app()) as c:
        yield c


def test_parity_route_shape(client, monkeypatch):
    async def fake_inventory(*, refresh=False):
        fake_inventory.refresh = refresh
        return [_inv("a", _conn()), _inv("b")]

    monkeypatch.setattr(library.connectors, "inventory", fake_inventory)
    monkeypatch.setattr(library.accounts, "all_accounts",
                        lambda: [("b", "anthropic"), ("a", "anthropic"), ("c", "copilot")])
    monkeypatch.setattr(library.configdir, "private_user_dirs", lambda n: {"agents"} if n == "b" else set())
    out = client.get("/api/library/parity?refresh=true", headers=IDENTITY_HEADERS).json()
    assert fake_inventory.refresh is True
    assert out["accounts"] == ["a", "b"]
    rows = {(r["kind"], r["key"]): r for r in out["rows"]}
    assert rows[("connector", "dir:gmail")]["cells"] == {"a": "present", "b": "missing"}
    assert rows[("skill", "alpha")]["cells"] == {"a": "present", "b": "present"}
    assert rows[("agent", "reviewer")]["cells"] == {"a": "present", "b": "private_copy"}
    assert "SECRET" not in json.dumps(out) and "http" not in json.dumps(out)


def test_lifted_save_refuses_on_worker(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBERPIT_HOME", str(tmp_path / "home"))
    assert lifted.load() == {}
    monkeypatch.setattr(lifted.fleet_role, "is_worker", lambda: True)
    with pytest.raises(RuntimeError):
        lifted.save({"k": LiftRecord("k", "s", "t")})
    monkeypatch.setattr(lifted.fleet_role, "is_worker", lambda: False)
    lifted.save({"k": LiftRecord("k", "s", "t")})
    assert lifted.load() == {"k": LiftRecord("k", "s", "t")}
    (tmp_path / "home" / "store" / "claudeai-lifted.json").write_text("not json")
    assert lifted.load() == {}

