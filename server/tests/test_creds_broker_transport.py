"""Edge → runner transport of Claude credential envelopes (#2629) and, riding the same push,
the MCP public view down and runner offers back (#3287), and the runner-local account store's
digest-gated view down and ledger-journal deltas back."""
import asyncio
import json
import logging
import socket
import time

import pytest

from server.ipc.creds_rpc import register_creds
from server.sessions import fleet_orchestrator as fo
from server.sessions.fleet_orchestrator import FleetOrchestrator
from viberpit import credential_envelope as ce
from viberpit import ledger_journal as lj
from viberpit import store_view as sv

# The store-view fields a new edge adds to every push; the pre-store-view assertions below
# look at the rest of the wire.
STORE_FIELDS = ("store_view", "primary", "ledger_acked_seq", "store_digest")


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path, monkeypatch):
    """Every push builds the store view from ``paths.root()`` and every handler call reads the
    runner store view + ledger journal: give each test its own root and state dir."""
    monkeypatch.setenv("VIBERPIT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("VIBERPIT_CLAUDE_CREDS_DIR", str(tmp_path))
    sv.reset_runner_store_view()
    lj.reset_runner_journal()
    from server.ipc import creds_rpc, runner_mcp
    creds_rpc._view_log.clear()          # module-level throttle: every test sees a first sighting
    monkeypatch.setattr(runner_mcp, "_shared_noted", None)
    yield
    sv.reset_runner_store_view()
    lj.reset_runner_journal()


def _wire_kw(kw: dict) -> dict:
    return {k: v for k, v in kw.items() if k not in STORE_FIELDS}


class _App:
    class state:
        rpc: dict = {}


def _wire(account="a", gen=1, token="tok"):
    return {"account": account, "kind": "setup_token", "token": token,
            "expires_at": None, "generation": gen}


def test_creds_sync_rpc_stores_and_acks(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBERPIT_CLAUDE_CREDS_DIR", str(tmp_path))
    ce.reset_runner_store()
    app = _App()
    app.state.rpc = {}
    register_creds(app)
    res = asyncio.run(app.state.rpc["creds_sync"]({"envelopes": [_wire(gen=3)], "lease_s": 60}))
    assert res == {"acks": {"a": 3}}
    assert ce.runner_store().launch_token("a") == "tok"
    # a superseded rotation is refused: the ack still reports the higher generation
    res = asyncio.run(app.state.rpc["creds_sync"]({"envelopes": [_wire(gen=2, token="old")],
                                                   "lease_s": 60}))
    assert res == {"acks": {"a": 3}}
    assert ce.runner_store().launch_token("a") == "tok"
    ce.reset_runner_store()


class _Router:
    def __init__(self, hosts):
        self._h = hosts

    def get(self, name):
        return self._h[name]

    def names(self):
        return list(self._h)


class _Runner:
    """Records each push as ``(envelopes, lease_s, kw)``; *offers* rides back as ``mcp_offers``
    (an old runner — ``offers=None`` — answers with acks only); *extra* is merged into the reply
    (``store_digest`` / ``ledger_deltas``)."""

    def __init__(self, ack=None, boom=False, offers=None, extra=None):
        self.ack, self.boom, self.offers, self.calls = ack, boom, offers, []
        self.extra: dict | None = extra

    async def creds_sync(self, envelopes, lease_s, **kw):
        if self.boom:
            raise RuntimeError("down")
        self.calls.append((envelopes, lease_s, kw))
        res = {"acks": self.ack if self.ack is not None
               else {e["account"]: e["generation"] for e in envelopes}}
        if self.offers is not None:
            res["mcp_offers"] = self.offers
        if self.extra is not None:
            res.update(self.extra)
        return res


def _mint_one(monkeypatch, rc=()):
    env = ce.Envelope("a", "setup_token", "tok", None, 2)
    monkeypatch.setattr("server.sessions.claude_authority.mint_envelopes", lambda names: [env])
    monkeypatch.setattr("server.sessions.claude_authority.mint_remote_control_envelopes",
                        lambda names: list(rc))
    monkeypatch.setattr("viberpit.accounts._anthropic_account_names", lambda: ["a"])


def _fleet(hosts):
    fleet = FleetOrchestrator(_Router(hosts), primary="dobby")

    async def _names():
        return list(hosts)
    fleet._fanout_names = _names
    return fleet


def test_push_credentials_fans_out_to_runners_only(monkeypatch, caplog):
    _mint_one(monkeypatch)
    ok, behind, dead, primary = _Runner(), _Runner(ack={"a": 1}), _Runner(boom=True), _Runner()
    fleet = _fleet({"dobby": primary, "r1": ok, "r2": behind, "r3": dead})
    out = asyncio.run(fleet.push_credentials(lease_s=90))
    assert out == {"r1": {"a": 2}, "r2": {"a": 1}}
    assert primary.calls == []
    assert ok.calls[0][1] == 90 and ok.calls[0][0][0]["token"] == "tok"
    assert "behind on accounts=['a']" in caplog.text


# --- the MCP public view rides the push; runner offers ride back (#3287) ------------------

STORE = {"k": {"accessToken": "a", "refreshToken": "RT-secret", "expiresAt": 1}, "junk": 3}


def test_push_carries_mcp_public_view_and_drop(monkeypatch):
    _mint_one(monkeypatch)
    monkeypatch.setattr("viberpit.creds.read_shared_mcp", lambda: STORE)
    monkeypatch.setattr("server.mcp_health.grants.purge_keys",
                        lambda store, **kw: frozenset({"gone"}) if store is STORE else pytest.fail(
                            "purge_keys must see the store the tick read"))
    ok = _Runner()
    asyncio.run(_fleet({"dobby": _Runner(), "r1": ok}).push_credentials())
    kw = _wire_kw(ok.calls[0][2])
    assert kw == {"mcp_bundles": {"k": {"accessToken": "a", "expiresAt": 1}}, "mcp_drop": ["gone"]}
    assert "RT-secret" not in json.dumps(kw)


def test_push_merges_runner_offers(monkeypatch, caplog):
    _mint_one(monkeypatch)
    monkeypatch.setattr("viberpit.creds.read_shared_mcp", dict)
    offers = {"k2": {"accessToken": "x", "refreshToken": "y-secret"}}
    merged: list = []
    monkeypatch.setattr("viberpit.creds.merge_shared_mcp",
                        lambda incoming, **kw: merged.append((incoming, kw)) or 1)
    with caplog.at_level(logging.INFO, logger=fo.log.name):
        out = asyncio.run(_fleet({"dobby": _Runner(), "r1": _Runner(offers=offers)}).push_credentials())
    assert out == {"r1": {"a": 2}}
    assert merged == [(offers, {})]
    assert "fleet.creds_sync host=r1 offered mcp bundle(s) keys=['k2']" in caplog.text
    assert "y-secret" not in caplog.text


def test_push_tolerates_runner_without_offers(monkeypatch):
    _mint_one(monkeypatch)
    monkeypatch.setattr("viberpit.creds.read_shared_mcp", dict)
    monkeypatch.setattr("viberpit.creds.merge_shared_mcp",
                        lambda incoming, **kw: pytest.fail("nothing to merge"))
    old = _Runner()                    # an old runner: acks only, no mcp_offers
    empty = _Runner(offers={})         # a new runner with nothing to offer
    out = asyncio.run(_fleet({"dobby": _Runner(), "r1": old, "r2": empty}).push_credentials())
    assert out == {"r1": {"a": 2}, "r2": {"a": 2}}


def test_push_merge_failure_is_a_warning_and_keeps_the_acks(monkeypatch, caplog):
    _mint_one(monkeypatch)
    monkeypatch.setattr("viberpit.creds.read_shared_mcp", dict)

    def boom(incoming, **kw):
        raise OSError("store locked")
    monkeypatch.setattr("viberpit.creds.merge_shared_mcp", boom)
    runner = _Runner(offers={"k2": {"accessToken": "x", "refreshToken": "y-secret"}})
    with caplog.at_level(logging.INFO, logger=fo.log.name):
        out = asyncio.run(_fleet({"dobby": _Runner(), "r1": runner}).push_credentials())
    assert out == {"r1": {"a": 2}}
    [rec] = [r for r in caplog.records if "merge" in r.getMessage()]
    assert rec.levelno == logging.WARNING and "host=r1" in rec.getMessage()
    assert "y-secret" not in caplog.text


def test_push_without_a_readable_store_still_pushes_envelopes(monkeypatch, caplog):
    """A broken MCP store must not cost the runners their Claude envelope lease: the push
    goes out without the MCP fields (so the runner keeps its cached view) and warns."""
    _mint_one(monkeypatch)

    def boom():
        raise OSError("store unreadable")
    monkeypatch.setattr("viberpit.creds.read_shared_mcp", boom)
    ok = _Runner()
    with caplog.at_level(logging.INFO, logger=fo.log.name):
        out = asyncio.run(_fleet({"dobby": _Runner(), "r1": ok}).push_credentials())
    assert out == {"r1": {"a": 2}}
    assert _wire_kw(ok.calls[0][2]) == {}
    assert any(r.levelno == logging.WARNING and "mcp view" in r.getMessage() for r in caplog.records)


# --- Remote Control envelopes ride the same push in their own field -------------------------

RC_ENV = ce.Envelope("a", ce.OAUTH_ACCESS, "rc-AT-secret", 9e9, 4, org_uuid="org-1")


def _rc_wire(gen=4, token="rc-AT-secret", **over):
    return {"account": "a", "kind": "oauth_access", "token": token, "expires_at": 9e9,
            "generation": gen, "org_uuid": "org-1", **over}


def test_push_carries_rc_envelopes_beside_the_inference_ones(monkeypatch):
    _mint_one(monkeypatch, rc=[RC_ENV])
    monkeypatch.setattr("viberpit.creds.read_shared_mcp", dict)
    ok = _Runner()
    asyncio.run(_fleet({"dobby": _Runner(), "r1": ok}).push_credentials())
    envelopes, _lease, kw = ok.calls[0]
    assert [e["kind"] for e in envelopes] == ["setup_token"]          # inference unchanged
    assert kw["rc_envelopes"] == [_rc_wire()]
    assert "refresh" not in json.dumps(kw).lower()


def test_push_without_rc_envelopes_leaves_the_wire_as_before(monkeypatch):
    _mint_one(monkeypatch)
    monkeypatch.setattr("viberpit.creds.read_shared_mcp", dict)
    ok = _Runner()
    asyncio.run(_fleet({"dobby": _Runner(), "r1": ok}).push_credentials())
    assert "rc_envelopes" not in ok.calls[0][2]


def test_a_failed_rc_mint_never_costs_the_inference_lease(monkeypatch, caplog):
    _mint_one(monkeypatch)
    monkeypatch.setattr("viberpit.creds.read_shared_mcp", dict)

    def boom(names):
        raise OSError("slot unreadable")
    monkeypatch.setattr("server.sessions.claude_authority.mint_remote_control_envelopes", boom)
    ok = _Runner()
    with caplog.at_level(logging.INFO, logger=fo.log.name):
        out = asyncio.run(_fleet({"dobby": _Runner(), "r1": ok}).push_credentials())
    assert out == {"r1": {"a": 2}} and "rc_envelopes" not in ok.calls[0][2]
    assert any(r.levelno == logging.WARNING and "remote control" in r.getMessage()
               for r in caplog.records)


def test_a_runner_behind_on_rc_generations_is_a_warning(monkeypatch, caplog):
    _mint_one(monkeypatch, rc=[RC_ENV])
    monkeypatch.setattr("viberpit.creds.read_shared_mcp", dict)

    class _RcRunner(_Runner):
        async def creds_sync(self, envelopes, lease_s, **kw):
            res = await super().creds_sync(envelopes, lease_s, **kw)
            res["rc_acks"] = {"a": 3}
            return res
    with caplog.at_level(logging.INFO, logger=fo.log.name):
        asyncio.run(_fleet({"dobby": _Runner(), "r1": _RcRunner()}).push_credentials())
    assert "behind on remote control accounts=['a']" in caplog.text
    assert "rc-AT-secret" not in caplog.text


def _rpc(tmp_path, monkeypatch, orchestrator=None):
    monkeypatch.setenv("VIBERPIT_CLAUDE_CREDS_DIR", str(tmp_path))
    ce.reset_runner_store()
    app = _App()
    app.state.rpc = {}
    app.state.orchestrator = orchestrator    # class-level state: always (re)set
    register_creds(app)
    return app.state.rpc["creds_sync"]


def test_creds_sync_rpc_stores_rc_envelopes_and_acks_them(tmp_path, monkeypatch):
    sync = _rpc(tmp_path, monkeypatch)
    try:
        res = asyncio.run(sync({"envelopes": [_wire(gen=3)], "lease_s": 60,
                                "rc_envelopes": [_rc_wire()]}))
        assert res == {"acks": {"a": 3}, "rc_acks": {"a": 4}}
        held = ce.rc_runner_store().launch_envelope("a")
        assert (held.token, held.org_uuid) == ("rc-AT-secret", "org-1")
        assert ce.runner_store().launch_token("a") == "tok"           # inference untouched
        # A superseded rotation is refused; the ack still names the higher generation.
        res = asyncio.run(sync({"envelopes": [_wire(gen=3)], "lease_s": 60,
                                "rc_envelopes": [_rc_wire(gen=2, token="old")]}))
        assert res["rc_acks"] == {"a": 4}
        # An edge that vends none (or an old edge, which never sends the field): dropped.
        res = asyncio.run(sync({"envelopes": [_wire(gen=3)], "lease_s": 60}))
        assert res == {"acks": {"a": 3}}
        assert ce.rc_runner_store().launch_envelope("a") is None
    finally:
        ce.reset_runner_store()


def test_malformed_rc_envelopes_are_skipped_never_fail_the_sync(tmp_path, monkeypatch):
    sync = _rpc(tmp_path, monkeypatch)
    try:
        bad = [{"account": "a"}, _rc_wire(kind="setup_token"), _rc_wire(org_uuid=None), "x"]
        res = asyncio.run(sync({"envelopes": [_wire(gen=3)], "lease_s": 60,
                                "rc_envelopes": bad}))
        assert res == {"acks": {"a": 3}}
        assert ce.rc_runner_store().launch_envelope("a") is None
    finally:
        ce.reset_runner_store()


def test_creds_sync_tells_the_orchestrator(tmp_path, monkeypatch):
    calls = []

    class _Orch:
        def remote_control_credentials_synced(self):
            calls.append(1)
    sync = _rpc(tmp_path, monkeypatch, orchestrator=_Orch())
    try:
        asyncio.run(sync({"envelopes": [], "lease_s": 60, "rc_envelopes": [_rc_wire()]}))
        assert calls == [1]
    finally:
        ce.reset_runner_store()


# --- the runner-local account store: digest-gated view down, ledger deltas back -------------

def _seed_primary_store(status="ok"):
    """A primary store with one manifest account, its capture and a ledger row."""
    from viberpit import account_registry, ledger, paths
    account_registry.register_account("a", "anthropic")
    paths.store_dir().mkdir(parents=True, exist_ok=True)
    paths.store_claude_json_path("a").write_text(json.dumps({"userID": "u"}))
    with ledger.locked_ledger() as led:
        ledger.set_status(led, "a", status)


class _ViewRunner(_Runner):
    """A new runner: holds the last view it was sent and answers with its digest."""

    held: str | None = None

    async def creds_sync(self, envelopes, lease_s, **kw):
        if "store_view" in kw:
            self.held = kw["store_view"]["digest"]
        res = await super().creds_sync(envelopes, lease_s, **kw)
        if self.held is not None:
            res["store_digest"] = self.held
        return res


def _push(fleet):
    return asyncio.run(fleet.push_credentials())


def test_push_sends_the_store_view_only_when_the_digest_differs(monkeypatch, caplog):
    from viberpit import paths
    _mint_one(monkeypatch)
    monkeypatch.setattr("viberpit.creds.read_shared_mcp", dict)
    _seed_primary_store()
    runner = _ViewRunner()
    fleet = _fleet({"dobby": _Runner(), "r1": runner})
    with caplog.at_level(logging.INFO, logger=fo.log.name):
        _push(fleet)
    kw = runner.calls[0][2]
    view = kw["store_view"]
    assert set(view) == {*sv.VIEW_KEYS, "digest"}
    assert view["digest"] == sv.digest(view)
    assert set(view["claude_json"]) == {"a"} and view["ledger"]["a"]["status"] == "ok"
    assert kw["primary"] == socket.gethostname()
    assert f"fleet.creds_sync host=r1 store view sent digest={view['digest']}" in caplog.text
    # the runner acked that digest: the next tick carries no view
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=fo.log.name):
        _push(fleet)
    assert "store_view" not in runner.calls[1][2] and "primary" not in runner.calls[1][2]
    # ...but the digest rides every tick, so the runner renews its view lease
    assert runner.calls[0][2]["store_digest"] == runner.calls[1][2]["store_digest"] == view["digest"]
    assert "store view sent" not in caplog.text
    # a changed store file changes the digest: the view rides again
    paths.config_path().write_text(json.dumps({"rotation": "changed"}))
    _push(fleet)
    again = runner.calls[2][2]["store_view"]
    assert again["config"] == {"rotation": "changed"} and again["digest"] != view["digest"]


def test_an_old_runner_is_resent_the_view_every_tick(monkeypatch):
    """A runner that never answers ``store_digest`` (an old daemon) never acks the view, so the
    edge keeps offering it; the old daemon ignores the field."""
    _mint_one(monkeypatch)
    monkeypatch.setattr("viberpit.creds.read_shared_mcp", dict)
    _seed_primary_store()
    old = _Runner()
    fleet = _fleet({"dobby": _Runner(), "r1": old})
    _push(fleet)
    _push(fleet)
    assert all("store_view" in kw for _e, _l, kw in old.calls)


def test_push_without_a_readable_view_still_pushes_envelopes(monkeypatch, caplog):
    _mint_one(monkeypatch)
    monkeypatch.setattr("viberpit.creds.read_shared_mcp", dict)

    def boom():
        raise OSError("store unreadable")
    monkeypatch.setattr("server.sessions.store_view_publish.build_store_view", boom)
    ok = _Runner()
    with caplog.at_level(logging.INFO, logger=fo.log.name):
        out = _push(_fleet({"dobby": _Runner(), "r1": ok}))
    assert out == {"r1": {"a": 2}}
    kw = ok.calls[0][2]
    assert "store_view" not in kw and "primary" not in kw
    assert "mcp_bundles" in kw                                  # the MCP view still rides
    [rec] = [r for r in caplog.records if "store view unreadable" in r.getMessage()]
    assert rec.levelno == logging.WARNING and rec.exc_info is not None


def test_push_withholds_a_view_with_secret_shaped_values(monkeypatch, caplog):
    from viberpit import paths
    _mint_one(monkeypatch)
    monkeypatch.setattr("viberpit.creds.read_shared_mcp", dict)
    _seed_primary_store()
    paths.store_claude_json_path("a").write_text(json.dumps(
        {"mcpServers": {"s": {"headers": {"Authorization": "Bearer leaked-value"}}}}))
    ok = _Runner()
    with caplog.at_level(logging.INFO, logger=fo.log.name):
        out = _push(_fleet({"dobby": _Runner(), "r1": ok}))
    assert out == {"r1": {"a": 2}}
    assert "store_view" not in ok.calls[0][2]
    assert "store_digest" not in ok.calls[0][2]       # no lease renewal for a withheld view
    [rec] = [r for r in caplog.records if "withheld" in r.getMessage()]
    assert rec.levelno == logging.WARNING
    assert rec.getMessage() == ("fleet.creds_sync store view withheld: secret-shaped values or "
                                "secret-named keys at "
                                "['claude_json.a.mcpServers.s.headers.Authorization']")
    assert "leaked-value" not in caplog.text


def test_a_standing_withheld_or_unreadable_view_warns_once_per_window(monkeypatch, caplog):
    from viberpit import paths
    _mint_one(monkeypatch)
    monkeypatch.setattr("viberpit.creds.read_shared_mcp", dict)
    _seed_primary_store()
    paths.store_claude_json_path("a").write_text(json.dumps({"k": "Bearer leaked-value"}))
    fleet = _fleet({"dobby": _Runner(), "r1": _Runner()})
    with caplog.at_level(logging.DEBUG, logger=fo.log.name):
        for _ in range(3):
            _push(fleet)
    withheld = [r for r in caplog.records if "withheld" in r.getMessage()]
    assert [r.levelno for r in withheld] == [logging.WARNING, logging.DEBUG, logging.DEBUG]
    caplog.clear()

    def boom():
        raise OSError("store unreadable")
    monkeypatch.setattr("server.sessions.store_view_publish.build_store_view", boom)
    with caplog.at_level(logging.DEBUG, logger=fo.log.name):
        for _ in range(3):
            _push(fleet)
    unreadable = [r for r in caplog.records if "store view unreadable" in r.getMessage()]
    assert [r.levelno for r in unreadable] == [logging.WARNING, logging.DEBUG, logging.DEBUG]


def _delta(seq, value=9.0, account="a", field="reservationUntil"):
    return {"seq": seq, "ts": time.time(), "account": account, "field": field, "value": value}


def test_push_applies_runner_ledger_deltas_and_acks_the_seq(monkeypatch, caplog):
    from viberpit import ledger
    from server.sessions import runner_ledger_seqs
    _mint_one(monkeypatch)
    monkeypatch.setattr("viberpit.creds.read_shared_mcp", dict)
    _seed_primary_store()
    runner = _Runner(extra={"ledger_deltas": [_delta(1)]})
    fleet = _fleet({"dobby": _Runner(), "r1": runner})
    with caplog.at_level(logging.INFO, logger=fo.log.name):
        _push(fleet)
    assert "ledger_acked_seq" not in runner.calls[0][2]       # nothing acked yet
    assert ledger.read_ledger()["accounts"]["a"]["reservationUntil"] == 9.0
    assert runner_ledger_seqs.load() == {"r1": 1}
    [rec] = [r for r in caplog.records if "ledger_deltas" in r.getMessage()]
    assert rec.levelno == logging.INFO and rec.getMessage() == (
        "fleet.creds_sync host=r1 ledger_deltas applied=1 skipped_seq=0 ignored_field=0 "
        "stale_generation=0")
    runner.extra = None
    _push(fleet)
    assert runner.calls[1][2]["ledger_acked_seq"] == 1
    # the watermark survives an edge restart: a fresh fleet loads it from disk
    fresh = _Runner()
    _push(_fleet({"dobby": _Runner(), "r1": fresh}))
    assert fresh.calls[0][2]["ledger_acked_seq"] == 1


def test_an_ignored_delta_field_is_a_warning(monkeypatch, caplog):
    _mint_one(monkeypatch)
    monkeypatch.setattr("viberpit.creds.read_shared_mcp", dict)
    _seed_primary_store()
    runner = _Runner(extra={"ledger_deltas": [_delta(1, field="credentialAuthority", value="x")]})
    with caplog.at_level(logging.INFO, logger=fo.log.name):
        _push(_fleet({"dobby": _Runner(), "r1": runner}))
    [rec] = [r for r in caplog.records if "ledger_deltas" in r.getMessage()]
    assert rec.levelno == logging.WARNING and "ignored_field=1" in rec.getMessage()


def test_a_restarted_runner_journal_is_applied_not_skipped(monkeypatch, caplog):
    """A worker whose journal was reset starts again at seq 1, below the stored watermark: the
    edge warns and applies from the new lowest seq instead of skipping it all as acked."""
    from viberpit import ledger
    from server.sessions import runner_ledger_seqs
    _mint_one(monkeypatch)
    monkeypatch.setattr("viberpit.creds.read_shared_mcp", dict)
    _seed_primary_store()
    runner_ledger_seqs.save({"r1": 10})
    runner = _Runner(extra={"ledger_deltas": [_delta(1, value=5.0), _delta(2, value=7.0)]})
    with caplog.at_level(logging.INFO, logger=fo.log.name):
        _push(_fleet({"dobby": _Runner(), "r1": runner}))
    assert runner.calls[0][2]["ledger_acked_seq"] == 10
    assert ("fleet.creds_sync host=r1 ledger journal seq restarted (lowest=1, acked=10)"
            in caplog.text)
    assert ledger.read_ledger()["accounts"]["a"]["reservationUntil"] == 7.0
    assert runner_ledger_seqs.load() == {"r1": 2}


def test_a_corrupt_seqs_file_still_pushes_envelopes(monkeypatch, caplog):
    """One bad watermark file must not cost every runner its lease: it reads as ``{}``."""
    from viberpit import paths
    _mint_one(monkeypatch)
    monkeypatch.setattr("viberpit.creds.read_shared_mcp", dict)
    paths.store_dir().mkdir(parents=True, exist_ok=True)
    (paths.store_dir() / "runner-ledger-seqs.json").write_text("{corrupt")
    ok = _Runner(extra={"ledger_deltas": [_delta(1)]})
    with caplog.at_level(logging.WARNING):
        out = _push(_fleet({"dobby": _Runner(), "r1": ok}))
    assert out == {"r1": {"a": 2}}
    assert "ledger_acked_seq" not in ok.calls[0][2]
    assert "runner ledger seqs unreadable" in caplog.text


def test_a_runner_without_store_fields_leaves_the_edge_as_before(monkeypatch):
    from viberpit import ledger
    from server.sessions import runner_ledger_seqs
    _mint_one(monkeypatch)
    monkeypatch.setattr("viberpit.creds.read_shared_mcp", dict)
    _seed_primary_store()
    before = ledger.read_ledger()
    old = _Runner()                                             # acks only
    fleet = _fleet({"dobby": _Runner(), "r1": old})
    assert _push(fleet) == {"r1": {"a": 2}}
    assert _push(fleet) == {"r1": {"a": 2}}
    assert fleet._store_digests == {}
    assert runner_ledger_seqs.load() == {}
    assert ledger.read_ledger() == before
    assert all("ledger_acked_seq" not in kw for _e, _l, kw in old.calls)


# --- worker side: the creds_sync handler materializes the view and answers its journal ------

def _primary_view(status="ok", config=None):
    view = {"manifest": {"version": 1, "accounts": {"a": {"provider": "anthropic"}}},
            "config": config if config is not None else {"rotation": "x"},
            "ledger": {"a": {"status": status}},
            "claude_json": {"a": {"userID": "u"}},
            "claude_shared": {"mcpServers": {}}, "mcp_clients": {}}
    return {**view, "digest": sv.digest(view)}


LOCAL_MOUNTS = [("/", "ext4")]


def _mount_table(monkeypatch, table):
    """Route the materialize gate's mount check through the real logic against *table*."""
    from server.ipc import runner_mcp
    from server.obs import logdir
    monkeypatch.setattr(runner_mcp, "is_shared_dir",
                        lambda path, *, mounts=None: logdir.is_shared_dir(path, mounts=table))


def _worker_rpc(tmp_path, monkeypatch, mounts=LOCAL_MOUNTS):
    """A worker handler whose ``root()`` is (by default) provably host-local."""
    monkeypatch.setenv("VIBERPIT_DAEMON_ROLE", "worker")
    _mount_table(monkeypatch, mounts)
    return _rpc(tmp_path, monkeypatch)


def test_creds_sync_rpc_materializes_the_view_and_returns_digest_and_deltas(tmp_path, monkeypatch):
    from viberpit import fleet_role, ledger, paths
    sync = _worker_rpc(tmp_path, monkeypatch)
    view = _primary_view()
    try:
        res = asyncio.run(sync({"envelopes": [_wire(gen=3)], "lease_s": 60,
                                "store_view": view, "primary": "thready"}))
        assert res == {"acks": {"a": 3}, "store_digest": view["digest"]}
        assert json.loads(paths.accounts_manifest_path().read_text())["accounts"] == {
            "a": {"provider": "anthropic"}}
        assert json.loads(paths.store_claude_json_path("a").read_text()) == {"userID": "u"}
        assert json.loads(fleet_role.sentinel_path().read_text())["primary"] == "thready"
        # a worker-side ledger write is journaled and rides back on the next sync
        with ledger.locked_ledger() as led:
            led["accounts"]["a"]["reservationUntil"] = 42.0
        res = asyncio.run(sync({"envelopes": [_wire(gen=3)], "lease_s": 60}))
        [rec] = res["ledger_deltas"]
        assert (rec["seq"], rec["account"], rec["field"], rec["value"]) == (
            1, "a", "reservationUntil", 42.0)
        assert res["store_digest"] == view["digest"]
        # the edge acks it: the journal is empty again
        res = asyncio.run(sync({"envelopes": [_wire(gen=3)], "lease_s": 60,
                                "ledger_acked_seq": 1}))
        assert "ledger_deltas" not in res
        assert lj.runner_journal().pending() == []
    finally:
        ce.reset_runner_store()


def test_creds_sync_rpc_without_store_view_is_unchanged(tmp_path, monkeypatch):
    from viberpit import paths
    sync = _worker_rpc(tmp_path, monkeypatch)
    try:
        # a worker that never received a view answers an old edge exactly as before
        assert asyncio.run(sync({"envelopes": [_wire(gen=3)], "lease_s": 60})) == {
            "acks": {"a": 3}}
        assert not paths.accounts_manifest_path().exists()
        # once materialized, a push without the view leaves the files alone
        asyncio.run(sync({"envelopes": [_wire(gen=3)], "lease_s": 60,
                          "store_view": _primary_view()}))
        before = {p: p.read_bytes() for p in (paths.accounts_manifest_path(),
                                              paths.config_path(), paths.ledger_path())}
        res = asyncio.run(sync({"envelopes": [_wire(gen=3)], "lease_s": 60}))
        assert set(res) == {"acks", "store_digest"}
        assert {p: p.read_bytes() for p in before} == before
    finally:
        ce.reset_runner_store()


def test_creds_sync_rpc_replays_pending_journal_over_the_view(tmp_path, monkeypatch):
    """A delta the primary has not applied yet must survive a fresh view: materialize replays
    the pending journal over the pushed ledger."""
    from viberpit import ledger
    sync = _worker_rpc(tmp_path, monkeypatch)
    try:
        asyncio.run(sync({"envelopes": [], "lease_s": 60, "store_view": _primary_view()}))
        with ledger.locked_ledger() as led:
            led["accounts"]["a"]["status"] = "needs-reauth"
        # the primary's next view (a config change) still says ``ok`` for the account
        res = asyncio.run(sync({"envelopes": [], "lease_s": 60,
                                "store_view": _primary_view(config={"rotation": "y"})}))
        assert ledger.read_ledger()["accounts"]["a"]["status"] == "needs-reauth"
        assert [r["field"] for r in res["ledger_deltas"]] == ["status"]
    finally:
        ce.reset_runner_store()


def test_creds_sync_rpc_acks_before_replaying_so_an_applied_record_does_not_stick(
        tmp_path, monkeypatch):
    """The worker journals ``needs-reauth``; the primary applies it, then changes the status
    back to ``ok``. The next push acks the record AND carries the ``ok`` view: the ack must
    drop the record before the replay, or the stale value is replayed over the new view."""
    from viberpit import ledger
    sync = _worker_rpc(tmp_path, monkeypatch)
    try:
        asyncio.run(sync({"envelopes": [], "lease_s": 60, "store_view": _primary_view()}))
        lj.runner_journal().append([_delta(0, value=1.0)] * 4)       # seqs 1-4
        with ledger.locked_ledger() as led:
            led["accounts"]["a"]["status"] = "needs-reauth"           # seq 5
        assert [r["seq"] for r in lj.runner_journal().pending()][-1] == 5
        res = asyncio.run(sync({"envelopes": [], "lease_s": 60, "ledger_acked_seq": 5,
                                "store_view": _primary_view(status="ok", config={"r": 2})}))
        assert ledger.read_ledger()["accounts"]["a"]["status"] == "ok"
        assert "ledger_deltas" not in res
    finally:
        ce.reset_runner_store()


def test_creds_sync_rpc_keeps_the_acks_when_the_journal_is_unreadable(
        tmp_path, monkeypatch, caplog):
    sync = _worker_rpc(tmp_path, monkeypatch)

    def boom(*a, **kw):
        raise ValueError("journal corrupt")
    monkeypatch.setattr(lj.LedgerJournal, "ack", boom)
    monkeypatch.setattr(lj.LedgerJournal, "pending", boom)
    try:
        with caplog.at_level(logging.WARNING):
            res = asyncio.run(sync({"envelopes": [_wire(gen=3)], "lease_s": 60,
                                    "ledger_acked_seq": 1}))
        assert res == {"acks": {"a": 3}}
        assert "ledger journal ack failed" in caplog.text
        assert "ledger journal unreadable" in caplog.text
    finally:
        ce.reset_runner_store()


def test_creds_sync_rpc_skips_a_malformed_view_and_keeps_the_acks(tmp_path, monkeypatch, caplog):
    from viberpit import paths
    sync = _worker_rpc(tmp_path, monkeypatch)
    bad = dict(_primary_view(), claude_json={"../evil": {}})
    try:
        with caplog.at_level(logging.INFO):
            res = asyncio.run(sync({"envelopes": [_wire(gen=3)], "lease_s": 60, "store_view": bad}))
        assert res == {"acks": {"a": 3}}
        assert not paths.accounts_manifest_path().exists()
        [rec] = [r for r in caplog.records if "store view rejected" in r.getMessage()]
        assert rec.levelno == logging.WARNING and "claude_json" in rec.getMessage()
    finally:
        ce.reset_runner_store()


def test_creds_sync_rpc_ignores_a_store_view_on_a_primary_host(tmp_path, monkeypatch, caplog):
    """The view would overwrite the source of truth: only a worker materializes it."""
    from viberpit import paths
    sync = _rpc(tmp_path, monkeypatch)
    try:
        with caplog.at_level(logging.INFO):
            res = asyncio.run(sync({"envelopes": [_wire(gen=3)], "lease_s": 60,
                                    "store_view": _primary_view()}))
        assert res == {"acks": {"a": 3}}
        assert not paths.accounts_manifest_path().exists()
        assert any(r.levelno == logging.WARNING and "not a worker" in r.getMessage()
                   for r in caplog.records)
    finally:
        ce.reset_runner_store()


def test_remote_creds_sync_puts_store_fields_on_the_wire_only_when_set():
    """New edge → old daemon: with nothing to send, the request is exactly as before."""
    from server.sessions.remote import RemoteOrchestrator

    class _Client:
        def __init__(self):
            self.calls = []

        async def call(self, method, **kw):
            self.calls.append((method, kw))
            return {"acks": {}}
    client = _Client()
    ro = RemoteOrchestrator(client)
    asyncio.run(ro.creds_sync([], 60))
    asyncio.run(ro.creds_sync([], 60, store_view={"digest": "d"}, primary="thready",
                              ledger_acked_seq=0, store_digest="d" * 64))
    assert client.calls == [
        ("creds_sync", {"envelopes": [], "lease_s": 60}),
        ("creds_sync", {"envelopes": [], "lease_s": 60, "store_view": {"digest": "d"},
                        "primary": "thready", "ledger_acked_seq": 0,
                        "store_digest": "d" * 64}),
    ]


# --- C1: a worker whose root() is still the primary's mount never materializes -------------

def _shared_mounts(tmp_path):
    import os
    return [("/", "ext4"), (os.path.realpath(tmp_path / "home"), "fuse.sshfs")]


@pytest.mark.parametrize("table", ["shared", "unknown"])
def test_creds_sync_rpc_on_a_shared_root_caches_but_never_writes_the_store(
        tmp_path, monkeypatch, caplog, table):
    """rocky/dobby before the cutover: role=worker, ``~/.claude-accounts`` sshfs-mounted from
    the primary. Materializing would rewrite the PRIMARY's files and plant ``.runner-view``
    on it. The view is cached; nothing is written under ``VIBERPIT_HOME``. An unreadable
    mount table fails closed the same way."""
    from server.ipc import runner_mcp
    from viberpit import fleet_role, paths
    monkeypatch.setattr(runner_mcp, "_shared_noted", None)
    mounts = _shared_mounts(tmp_path) if table == "shared" else []
    home = tmp_path / "home"
    home.mkdir()
    sync = _worker_rpc(tmp_path, monkeypatch, mounts=mounts)
    view = _primary_view()
    try:
        with caplog.at_level(logging.INFO):
            for _ in range(2):
                res = asyncio.run(sync({"envelopes": [_wire(gen=3)], "lease_s": 60,
                                        "store_view": view, "primary": "thready"}))
                assert res == {"acks": {"a": 3}, "store_digest": view["digest"]}
            # a changed view is reported again
            changed = _primary_view(config={"rotation": "y"})
            asyncio.run(sync({"envelopes": [], "lease_s": 60, "store_view": changed,
                              "primary": "thready"}))
        assert sv.runner_store_view().held_digest() == changed["digest"]     # cached
        assert (tmp_path / "store-view.json").is_file()
        assert list(home.iterdir()) == []                  # no files, no sentinel
        assert not fleet_role.sentinel_path().exists()
        assert not paths.accounts_manifest_path().exists()
        notes = [r for r in caplog.records
                 if r.getMessage() == "runner store view cached; root is shared, not materializing"]
        assert [r.levelno for r in notes] == [logging.INFO, logging.INFO]  # once per digest
    finally:
        ce.reset_runner_store()


# --- I2: the view lease is renewed every tick and a lapsed one only warns -------------------

def test_a_matching_store_digest_renews_the_view_lease(tmp_path, monkeypatch):
    sync = _worker_rpc(tmp_path, monkeypatch)
    view = _primary_view()
    try:
        asyncio.run(sync({"envelopes": [], "lease_s": 60, "store_view": view}))
        store = sv.runner_store_view()
        first = store.synced_at()
        time.sleep(0.01)
        asyncio.run(sync({"envelopes": [], "lease_s": 60, "store_digest": "0" * 64}))
        assert store.synced_at() == first                              # mismatch: no renewal
        asyncio.run(sync({"envelopes": [], "lease_s": 60, "store_digest": view["digest"]}))
        assert store.synced_at() > first
        assert not store.is_stale()
    finally:
        ce.reset_runner_store()


def test_a_lapsed_view_lease_warns_once_per_window_and_never_refuses(tmp_path, monkeypatch, caplog):
    from server.ipc import creds_rpc
    sync = _worker_rpc(tmp_path, monkeypatch)
    creds_rpc._view_log.clear()
    view = _primary_view()
    try:
        asyncio.run(sync({"envelopes": [], "lease_s": 60, "store_view": view}))
        sv.runner_store_view().renew(view["digest"], 60, now=time.time() - 600)  # lapsed
        with caplog.at_level(logging.DEBUG, logger=creds_rpc.log.name):
            for _ in range(3):                                # an edge withholding the view
                res = asyncio.run(sync({"envelopes": [_wire(gen=3)], "lease_s": 60}))
                assert res["acks"] == {"a": 3}
        stale = [r for r in caplog.records if "runner store view stale" in r.getMessage()]
        assert [r.levelno for r in stale] == [logging.WARNING, logging.DEBUG, logging.DEBUG]
        assert "launches continue from the cached manifest" in stale[0].getMessage()
        assert sv.runner_store_view().view() is not None     # the cache is kept, not dropped
    finally:
        creds_rpc._view_log.clear()
        ce.reset_runner_store()
