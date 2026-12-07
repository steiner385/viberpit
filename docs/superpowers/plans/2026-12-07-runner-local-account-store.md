# Runner-Local Account Store Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A worker daemon runs sessions with `~/.claude-accounts` a plain local directory, fed by a digest-gated store view on the existing `creds_sync` push, and returns its ledger writes to the primary as a journal of per-field deltas in the ack.

**Architecture:** The edge (`FleetOrchestrator.push_credentials`) adds a `store_view` field group (manifest, config, ledger accounts map, captured per-account `.claude.json`, shared overlay, MCP client registry), sent only when the worker's last acked digest differs. The worker caches it beside the envelope cache, materializes it into the real files under `paths.root()`, and writes a `.runner-view` sentinel that makes every role gate read "worker" for CLI processes too. `locked_ledger()` on a worker diffs each write against the worker-writable field set into `LedgerJournal`; the ack carries pending records, the next push carries the acked seq, and the primary applies records under its own lock with a per-field merge table.

**Tech Stack:** Python 3.12 (CI) / 3.14 (rocky venv), pytest, existing daemon RPC (`server/ipc/daemon.py:register_rpc`), existing caches in `credential_envelope.state_dir()`.

**Spec:** `docs/superpowers/specs/2026-12-07-runner-local-account-store-design.md` (approved 2026-12-07; attachments-over-RPC is a separate plan).

## Global Constraints

- `paths.root()` stays `~/.claude-accounts` (`VIBERPIT_HOME` override unchanged). No path helper changes.
- A worker never creates `store/*.cred.json`, `store/oat/`, `store/copilot/`, `envelope-generations.json` or `rc-envelope-generations.json`. A worker never writes `accounts.json`, `config.json` or `store/` except through `materialize()`.
- No refresh token, slot or setup token in any new file or wire field. Every new cache file is `0600` in a `0700` dir (copy `McpViewStore._persist`).
- All new account-store IO on the daemon runs off the event loop (`asyncio.to_thread` in RPC handlers, as `creds_rpc.py` already does).
- Wire compatibility both ways: an old edge sends no `store_view`/`ledger_acked_seq` and must get exactly today's reply shape; an old worker returns no `store_digest`/`ledger_deltas` and the edge must behave as today.
- Logs name keys, accounts, counts and field names, never values.
- Core tests (`tests/`) run as `PYTHONPATH=$PWD/src /home/tony/GitHub/viberpit/.venv/bin/python -m pytest tests/<file> -q` (the shared venv imports another checkout's `viberpit` otherwise). Server tests run as `env -u VIBERPIT_DAEMON_ROLE -u VIBERPIT_SESSIOND_CLIENT_CERT -u VIBERPIT_SESSIOND_CLIENT_KEY /home/tony/GitHub/viberpit/.venv/bin/python -m pytest server/tests/<file> -q`. Before the final push run the four-step gate: `ruff check src/ server/`, `mypy server/ --ignore-missing-imports`, `pytest tests/`, `pytest server/tests/ -n 4 --dist loadfile --timeout=300` (background, tee to the scratch dir).
- Status values are spelled as the ledger spells them: `ok`, `needs-reauth`, `org-denied`.
- Commit messages end with `Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>`; write them to a file and pass `-F`.

## Deferred from the spec (deliberately)

- Spec §6a attachments over RPC: its own plan (`2026-12-07-attachments-over-rpc.md`, written after this one lands). The cutover (Task 9) is gated on both.
- Spec §8 "the fleet page's per-host row gains store view age": no per-host creds age exists in the UI today, so this is new UI surface; the edge and daemon log lines carry the age. Tracked in the follow-up plan.
- Spec §2 "store view stale, launches refused": the envelope lease already refuses launches on a silent edge (`oauth_launch_env` fails closed); the view lease is kept for `is_stale()` reporting only, so no second refusal path is added (constitution VI).

## Review Focus

1. A push from an **old edge** (no `store_view`) after the worker was cut over: the materialized files must stay as they are and launches must keep working from the cache. Test in Task 5.
2. A view arrives while a **pending journal record** exists for the same account/field: the worker's own write must survive the materialize (replay on top), and must disappear only after `ledger_acked_seq` covers it. Test in Task 3.
3. A modified or buggy worker sends a delta for an **edge-only field** (`enabled`): the primary must ignore it, count it and warn once, never apply it. Test in Task 4.
4. The **lease lapses** (edge silent > lease): a worker launch must fail closed with a clear reason while the materialized files remain readable for running sessions. Test in Task 2 and Task 6.
5. A **CLI process** on a cut-over host (no `VIBERPIT_DAEMON_ROLE`): `locked_manifest` must raise `ManifestNotWritable` and `is_refresh_authority()` must be False because the sentinel exists. Test in Task 1.

---

### Task 1: Store sentinel makes the worker role a host-level fact

**Files:**
- Modify: `src/viberpit/fleet_role.py`
- Test: `tests/test_fleet_role.py` (create)

**Interfaces:**
- Produces: `fleet_role.SENTINEL_NAME = ".runner-view"`, `fleet_role.sentinel_path() -> Path` (= `paths.root() / SENTINEL_NAME`), `fleet_role.write_sentinel(primary: str, now: float | None = None) -> None` (writes `{"primary": primary, "materialized_at": now}`, `0600`), `fleet_role.is_worker() -> bool` now True when the env says worker **or** `sentinel_path().is_file()`. `daemon_role()` is unchanged (env only) so a loud boot on a typo stays loud.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_fleet_role.py
import os
from tests.helpers import temp_env

def test_env_worker_is_worker(monkeypatch):
    with temp_env():
        monkeypatch.setenv("VIBERPIT_DAEMON_ROLE", "worker")
        from viberpit import fleet_role
        assert fleet_role.is_worker()

def test_sentinel_makes_an_env_less_process_a_worker(monkeypatch):
    with temp_env():
        monkeypatch.delenv("VIBERPIT_DAEMON_ROLE", raising=False)
        from viberpit import fleet_role, paths
        assert not fleet_role.is_worker()
        fleet_role.write_sentinel("thready", now=1.0)
        assert fleet_role.is_worker()
        assert oct(os.stat(fleet_role.sentinel_path()).st_mode)[-3:] == "600"
        assert fleet_role.sentinel_path().parent == paths.root()

def test_sentinel_closes_manifest_and_refresh_gates(monkeypatch):
    with temp_env():
        monkeypatch.delenv("VIBERPIT_DAEMON_ROLE", raising=False)
        from viberpit import fleet_role, account_registry, accounts
        fleet_role.write_sentinel("thready")
        assert not accounts.is_refresh_authority()
        import pytest
        with pytest.raises(account_registry.ManifestNotWritable):
            with account_registry.locked_manifest():
                pass
```

- [ ] **Step 2: Run to verify they fail**

Run: `PYTHONPATH=$PWD/src /home/tony/GitHub/viberpit/.venv/bin/python -m pytest tests/test_fleet_role.py -q`
Expected: FAIL — `AttributeError: module 'viberpit.fleet_role' has no attribute 'write_sentinel'`.

- [ ] **Step 3: Implement in `src/viberpit/fleet_role.py`**

Import `paths` lazily inside the functions (`paths` must not import `fleet_role`). `is_worker()` = `daemon_role() == WORKER or sentinel_path().is_file()`. Extend the module docstring with one paragraph: the sentinel is written by the store materializer (Task 2) so a CLI on a cut-over host cannot act as the primary.

- [ ] **Step 4: Run the new tests and the existing role consumers**

Run: `PYTHONPATH=$PWD/src /home/tony/GitHub/viberpit/.venv/bin/python -m pytest tests/test_fleet_role.py tests/test_account_registry.py tests/test_refresh_authority.py -q`
Expected: PASS.

- [ ] **Step 5: Commit** — `feat(fleet-role): .runner-view sentinel makes the worker role a host-level fact`

---

### Task 2: `StoreViewStore` — cache, lease, materialize

**Files:**
- Create: `src/viberpit/store_view.py`
- Test: `tests/test_store_view.py` (create)

**Interfaces:**
- Consumes: `credential_envelope.state_dir()`, `fleet_role.write_sentinel`, path helpers (`accounts_manifest_path`, `config_path`, `ledger_path`, `store_claude_json_path`, `shared_claude_json_path`, `shared_mcp_clients_path`, `ensure_root`).
- Produces:
  - `VIEW_KEYS = ("manifest", "config", "ledger", "claude_json", "claude_shared", "mcp_clients")`
  - `digest(view: Mapping) -> str` — sha256 hex of `json.dumps(view, sort_keys=True, separators=(",", ":"))` over the VIEW_KEYS only (never the `digest` key itself).
  - `class StoreViewStore(directory: Path | None = None)` with cache file `store-view.json`; methods `sync(view: Mapping, lease_s: float, *, primary: str = "", now: float | None = None) -> str` (returns the digest computed locally over VIEW_KEYS; keeps only VIEW_KEYS, so an extra `digest` key from the wire is dropped; persists only on change; stores `primary` for the sentinel; raises `ValueError` if any VIEW_KEY is missing or not a dict), `view() -> dict | None`, `held_digest() -> str | None`, `primary() -> str`, `is_stale(now: float | None = None) -> bool` (True until first sync and once `now - synced_at > lease_s`), `materialize(*, replay: Callable[[dict], None] | None = None) -> list[str]` (files written, relative to `root()`; the sentinel names the stored `primary`).
  - `runner_store_view() -> StoreViewStore` singleton, `reset_runner_store_view()`.
- `materialize()` writes: `accounts.json` ← `manifest`; `config.json` ← `config`; `ledger.json` ← `{"accounts": ledger}` after `replay(led)` if given; `store/<acct>.claude.json` for each key in `claude_json`; `store/claude.shared.json`; `store/mcp.clients.json`; then `fleet_role.write_sentinel(primary)`. Each file: skip when bytes unchanged, else temp + `os.replace`, `0600`; `store/` dir `0700` via `ensure_root()` semantics. Stale per-account `store/<acct>.claude.json` files not in the view are **removed** (the manifest defines the account set).

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_store_view.py
import json, os, time
from tests.helpers import temp_env

VIEW = {"manifest": {"version": 2, "accounts": {"a": {"provider": "anthropic"}}},
        "config": {"usage_cache_ttl_sec": 60},
        "ledger": {"a": {"status": "ok"}},
        "claude_json": {"a": {"oauthAccount": {"emailAddress": "a@x"}}},
        "claude_shared": {"mcpServers": {}},
        "mcp_clients": {"https://issuer/": {"client_id": "c"}}}

def test_digest_is_canonical_and_ignores_key_order():
    from viberpit import store_view as sv
    a = dict(VIEW); b = {k: VIEW[k] for k in reversed(list(VIEW))}
    assert sv.digest(a) == sv.digest(b) and len(sv.digest(a)) == 64

def test_sync_persists_0600_and_reports_digest(tmp_path):
    from viberpit import store_view as sv
    s = sv.StoreViewStore(tmp_path)
    assert s.is_stale() and s.view() is None
    d = s.sync(VIEW, lease_s=120, now=10.0)
    assert d == sv.digest(VIEW) == s.held_digest()
    assert oct(os.stat(tmp_path / "store-view.json").st_mode)[-3:] == "600"
    assert not s.is_stale(now=100.0) and s.is_stale(now=131.0)
    assert sv.StoreViewStore(tmp_path).view() == VIEW   # restart-safe

def test_sync_rejects_a_malformed_view(tmp_path):
    from viberpit import store_view as sv
    import pytest
    with pytest.raises(ValueError):
        sv.StoreViewStore(tmp_path).sync({"manifest": {}}, lease_s=60)

def test_materialize_writes_the_real_files_and_the_sentinel(tmp_path):
    with temp_env():
        from viberpit import store_view as sv, paths, fleet_role, ledger, account_registry
        (paths.ensure_root() / "store").mkdir(exist_ok=True)
        paths.store_claude_json_path("gone").write_text("{}")
        s = sv.StoreViewStore(tmp_path); s.sync(VIEW, lease_s=60, primary="thready")
        written = s.materialize()
        assert set(written) >= {"accounts.json", "config.json", "ledger.json",
                                "store/a.claude.json", "store/claude.shared.json", "store/mcp.clients.json"}
        assert json.loads(paths.config_path().read_text()) == VIEW["config"]
        assert ledger.read_ledger()["accounts"] == VIEW["ledger"]
        assert account_registry.load_manifest().to_dict()["accounts"]["a"]["provider"] == "anthropic"
        assert not paths.store_claude_json_path("gone").exists()
        assert fleet_role.sentinel_path().is_file()
        assert json.loads(fleet_role.sentinel_path().read_text())["primary"] == "thready"
        assert s.materialize() == []   # unchanged bytes: no rewrite
        assert not any(p.name.endswith(".cred.json") for p in paths.store_dir().iterdir())

def test_materialize_replays_onto_the_ledger(tmp_path):
    with temp_env():
        from viberpit import store_view as sv, ledger
        s = sv.StoreViewStore(tmp_path); s.sync(VIEW, lease_s=60)
        s.materialize(replay=lambda led: led["accounts"]["a"].__setitem__("reservationUntil", 99.0))
        assert ledger.read_ledger()["accounts"]["a"]["reservationUntil"] == 99.0
```

(`Manifest.from_dict`/`to_dict` shape: copy a minimal valid manifest from `tests/test_account_registry.py` into `VIEW["manifest"]` if `{"version": 2, "accounts": {...}}` is not what `Manifest.from_dict` expects.)

- [ ] **Step 2: Run to verify they fail**

Run: `PYTHONPATH=$PWD/src /home/tony/GitHub/viberpit/.venv/bin/python -m pytest tests/test_store_view.py -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'viberpit.store_view'`.

- [ ] **Step 3: Implement `src/viberpit/store_view.py`**

Mirror `McpViewStore` for lock, `_load`, `_persist`. Cache payload `{"synced_at", "lease_s", "digest", "view"}`. Module docstring: why the view is materialized into the real files (one reader per file, constitution VI) and why it is leased (a stale manifest must not keep launching a disabled account).

- [ ] **Step 4: Run tests** — Expected: PASS.

- [ ] **Step 5: Commit** — `feat(store-view): leased runner cache of the account store view, materialized into root()`

---

### Task 3: Ledger journal on the worker

**Files:**
- Create: `src/viberpit/ledger_journal.py`
- Modify: `src/viberpit/ledger.py:87-134` (`locked_ledger`)
- Modify: `src/viberpit/credential_envelope.py` (add `EnvelopeStore.held_generation(account) -> int | None`)
- Test: `tests/test_ledger_journal.py` (create), extend `tests/test_credential_envelope.py`

**Interfaces:**
- Produces in `ledger_journal.py`:
  - `WORKER_WRITABLE_FIELDS = frozenset({"status", "reservationUntil", "usage", "usageFetchFails", "usageFetchCooldownUntil"})`
  - `WORKER_STATUSES = frozenset({"ok", "needs-reauth", "org-denied"})`
  - `class LedgerJournal(directory: Path | None = None)`, cache file `ledger-journal.json` (`0600`): `append(records: list[dict]) -> None` (assigns `seq` monotonic from a persisted counter), `pending() -> list[dict]`, `ack(seq: int) -> int` (drops records `<= seq`, returns remaining count), `replay(led: dict) -> None` (applies pending records' `value` onto `led["accounts"][account][field]`; `None` value deletes the field).
  - `diff_accounts(before: Mapping, after: Mapping, *, now: float, generation_for: Callable[[str], int | None]) -> tuple[list[dict], list[tuple[str, str]]]` — returns `(records, refused)`; a record is `{"ts", "account", "field", "value"}` plus `"generation": generation_for(account)` when `field == "status"`; `refused` lists `(account, field)` for changed fields outside `WORKER_WRITABLE_FIELDS` and for a `status` value outside `WORKER_STATUSES`.
  - `runner_journal() -> LedgerJournal`, `reset_runner_journal()`.
- `ledger.locked_ledger()` on a worker (`fleet_role.is_worker()`): deep-copy `data["accounts"]` before `yield`; after the body call `diff_accounts`; for each refused `(account, field)` restore the pre-value in `data` and `log.warning("ledger journal field refused account=%s field=%s", …)`; `runner_journal().append(records)` **before** the atomic write of the local file (a crash between the two loses at most a local write that the next materialize reconstructs from the primary; the reverse order would lose a record).
- `EnvelopeStore.held_generation(account)` returns the held envelope's generation or `None`.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_ledger_journal.py
from tests.helpers import temp_env

def test_diff_journals_only_worker_fields_and_refuses_the_rest():
    from viberpit import ledger_journal as lj
    before = {"a": {"status": "ok", "enabled": True, "usage": {"fetched_at": "t0"}}}
    after = {"a": {"status": "needs-reauth", "enabled": False, "usage": {"fetched_at": "t1"},
                   "reservationUntil": 5.0}}
    recs, refused = lj.diff_accounts(before, after, now=1.0, generation_for=lambda a: 7)
    assert refused == [("a", "enabled")]
    by_field = {r["field"]: r for r in recs}
    assert set(by_field) == {"status", "usage", "reservationUntil"}
    assert by_field["status"]["generation"] == 7 and by_field["status"]["value"] == "needs-reauth"
    assert "generation" not in by_field["usage"]

def test_diff_refuses_a_non_worker_status_value():
    from viberpit import ledger_journal as lj
    _, refused = lj.diff_accounts({"a": {}}, {"a": {"status": "disabled"}}, now=1.0, generation_for=lambda a: None)
    assert refused == [("a", "status")]

def test_journal_seq_ack_and_replay(tmp_path):
    from viberpit import ledger_journal as lj
    j = lj.LedgerJournal(tmp_path)
    j.append([{"ts": 1.0, "account": "a", "field": "reservationUntil", "value": 9.0}])
    j.append([{"ts": 2.0, "account": "a", "field": "status", "value": "ok", "generation": 1}])
    assert [r["seq"] for r in j.pending()] == [1, 2]
    assert lj.LedgerJournal(tmp_path).pending() == j.pending()     # restart-safe
    led = {"accounts": {"a": {"status": "needs-reauth"}}}
    j.replay(led)
    assert led["accounts"]["a"] == {"status": "ok", "reservationUntil": 9.0}
    assert j.ack(1) == 1 and [r["seq"] for r in j.pending()] == [2]
    j.append([{"ts": 3.0, "account": "b", "field": "status", "value": "ok"}])
    assert j.pending()[-1]["seq"] == 3                              # seq never reused after ack

def test_locked_ledger_on_a_worker_journals_and_reverts_refused_fields(monkeypatch, caplog, tmp_path):
    with temp_env():
        monkeypatch.setenv("VIBERPIT_DAEMON_ROLE", "worker")
        monkeypatch.setenv("VIBERPIT_CLAUDE_CREDS_DIR", str(tmp_path))   # journal + envelope caches
        from viberpit import ledger, ledger_journal as lj, credential_envelope as ce
        lj.reset_runner_journal(); ce.reset_runner_store()
        with ledger.locked_ledger() as led:
            ledger.set_status(led, "a", "ok")
            ledger.set_account_enabled(led, "a", False)
        assert [ (r["field"], r["value"]) for r in lj.runner_journal().pending()] == [("status", "ok")]
        assert "enabled" not in ledger.read_ledger()["accounts"]["a"]
        assert "ledger journal field refused" in caplog.text

def test_locked_ledger_on_the_primary_journals_nothing(monkeypatch):
    with temp_env():
        monkeypatch.delenv("VIBERPIT_DAEMON_ROLE", raising=False)
        from viberpit import ledger, ledger_journal as lj
        lj.reset_runner_journal()
        with ledger.locked_ledger() as led:
            ledger.set_status(led, "a", "ok")
        assert lj.runner_journal().pending() == []
```

Add to `tests/test_credential_envelope.py`: `test_held_generation` — after `sync([Envelope(account="a", …, generation=4)], 60)`, `store.held_generation("a") == 4` and `held_generation("zz") is None`.

- [ ] **Step 2: Run to verify they fail** — Expected: `ModuleNotFoundError` / `AttributeError`.

- [ ] **Step 3: Implement** `ledger_journal.py`, the `locked_ledger` change, `held_generation`.

`locked_ledger` keeps its signature and docstring; add a paragraph: on a worker the file is host-local and every write is also journaled for the primary (spec §3). The journal's `generation_for` is `lambda a: credential_envelope.runner_store().held_generation(a)`.

- [ ] **Step 4: Run** `tests/test_ledger_journal.py tests/test_ledger.py tests/test_credential_envelope.py tests/test_refresh_authority.py` — Expected: PASS.

- [ ] **Step 5: Commit** — `feat(ledger): worker writes journal per-field deltas for the primary`

---

### Task 4: Applying runner deltas on the primary

**Files:**
- Modify: `src/viberpit/ledger.py` (append `apply_runner_deltas`)
- Create: `server/sessions/runner_ledger_seqs.py`
- Test: `tests/test_ledger_apply_runner_deltas.py` (create), `server/tests/test_runner_ledger_seqs.py` (create)

**Interfaces:**
- Produces: `ledger.apply_runner_deltas(led: dict, records: list[dict], *, current_generations: Mapping[str, int], after_seq: int, now_ts: float) -> tuple[int, dict]` → `(highest_seq_seen, {"applied": n, "skipped_seq": n, "ignored_field": n, "stale_generation": n})`. Rules (spec §4): skip `seq <= after_seq`; `reservationUntil` → `max`; `usage` → apply iff record `fetched_at` newer than local `usage.fetched_at` (missing local = apply); `status` → only `WORKER_STATUSES`, last-writer by `ts` against a per-account `statusTs` the function keeps in the account map; `needs-reauth`/`org-denied` applied only if `record.get("generation") == current_generations.get(account)` (else `stale_generation`); `usageFetchFails`/`usageFetchCooldownUntil` → newer `ts` wins (keep a `backoffTs`); anything else → `ignored_field`. Pure; no IO; log nothing (the caller logs).
- Produces: `runner_ledger_seqs.load() -> dict[str, int]`, `runner_ledger_seqs.save(seqs: dict[str, int]) -> None` on `paths.store_dir() / "runner-ledger-seqs.json"` (`0600`, atomic) — the edge's per-host acked seq.
- `current_generations` comes from `claude_authority`: add `claude_authority.current_generations(accounts: list[str]) -> dict[str, int]` reading `_generation_path()` (no bump, no mint).

- [ ] **Step 1: Write the failing tests** (one test per table row plus the skips)

```python
# tests/test_ledger_apply_runner_deltas.py
from viberpit import ledger

def rec(seq, field, value, account="a", ts=10.0, **kw):
    return {"seq": seq, "ts": ts, "account": account, "field": field, "value": value, **kw}

def test_reservation_takes_the_max():
    led = {"accounts": {"a": {"reservationUntil": 50.0}}}
    ledger.apply_runner_deltas(led, [rec(1, "reservationUntil", 40.0)], current_generations={}, after_seq=0, now_ts=0)
    assert led["accounts"]["a"]["reservationUntil"] == 50.0
    ledger.apply_runner_deltas(led, [rec(2, "reservationUntil", 60.0)], current_generations={}, after_seq=1, now_ts=0)
    assert led["accounts"]["a"]["reservationUntil"] == 60.0

def test_usage_newer_fetched_at_wins():
    led = {"accounts": {"a": {"usage": {"fetched_at": "2026-12-07T10:00:00+00:00"}}}}
    older = {"fetched_at": "2026-12-07T09:00:00+00:00"}; newer = {"fetched_at": "2026-12-07T11:00:00+00:00"}
    ledger.apply_runner_deltas(led, [rec(1, "usage", older)], current_generations={}, after_seq=0, now_ts=0)
    assert led["accounts"]["a"]["usage"]["fetched_at"].endswith("10:00:00+00:00")
    ledger.apply_runner_deltas(led, [rec(2, "usage", newer)], current_generations={}, after_seq=1, now_ts=0)
    assert led["accounts"]["a"]["usage"] == newer

def test_needs_reauth_requires_the_current_generation():
    led = {"accounts": {"a": {"status": "ok"}}}
    _, stats = ledger.apply_runner_deltas(led, [rec(1, "status", "needs-reauth", generation=3)],
                                          current_generations={"a": 4}, after_seq=0, now_ts=0)
    assert led["accounts"]["a"]["status"] == "ok" and stats["stale_generation"] == 1
    ledger.apply_runner_deltas(led, [rec(2, "status", "needs-reauth", generation=4)],
                               current_generations={"a": 4}, after_seq=1, now_ts=0)
    assert led["accounts"]["a"]["status"] == "needs-reauth"

def test_ok_status_needs_no_generation_and_is_last_writer_by_ts():
    led = {"accounts": {"a": {"status": "needs-reauth", "statusTs": 20.0}}}
    ledger.apply_runner_deltas(led, [rec(1, "status", "ok", ts=15.0)], current_generations={}, after_seq=0, now_ts=0)
    assert led["accounts"]["a"]["status"] == "needs-reauth"
    ledger.apply_runner_deltas(led, [rec(2, "status", "ok", ts=25.0)], current_generations={}, after_seq=1, now_ts=0)
    assert led["accounts"]["a"]["status"] == "ok"

def test_edge_only_fields_and_old_seqs_are_ignored():
    led = {"accounts": {"a": {"enabled": True}}}
    hi, stats = ledger.apply_runner_deltas(
        led, [rec(1, "enabled", False), rec(3, "reservationUntil", 1.0), rec(2, "nickname", "x")],
        current_generations={}, after_seq=2, now_ts=0)
    assert led["accounts"]["a"]["enabled"] is True and "nickname" not in led["accounts"]["a"]
    assert hi == 3 and stats == {"applied": 1, "skipped_seq": 2, "ignored_field": 0, "stale_generation": 0}
```

(`skipped_seq` counts records with `seq <= after_seq` before any field check; adjust the last assertion if the implementer orders checks differently — the plan's rule is seq first.)

```python
# server/tests/test_runner_ledger_seqs.py
def test_seqs_round_trip_and_are_private(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBERPIT_HOME", str(tmp_path))
    from server.sessions import runner_ledger_seqs as s
    assert s.load() == {}
    s.save({"rocky": 12}); assert s.load() == {"rocky": 12}
    import os; assert oct(os.stat(tmp_path / "store" / "runner-ledger-seqs.json").st_mode)[-3:] == "600"
```

- [ ] **Step 2: Run to verify they fail** — Expected: `AttributeError: … has no attribute 'apply_runner_deltas'` / `ModuleNotFoundError`.

- [ ] **Step 3: Implement** the three pieces. `statusTs`/`backoffTs` are plain ledger fields the applier owns; add them to a module constant `APPLIER_FIELDS` with a one-line comment so `diff_accounts` never journals them (they are not in `WORKER_WRITABLE_FIELDS`, so a worker's local copy of them is refused — that is correct).

- [ ] **Step 4: Run** the two new files plus `tests/test_ledger.py` and `server/tests/test_claude_authority.py` — Expected: PASS.

- [ ] **Step 5: Commit** — `feat(ledger): apply runner deltas on the primary with a per-field merge table`

---

### Task 5: The view and the deltas ride `creds_sync`

**Files:**
- Create: `server/sessions/store_view_publish.py`
- Modify: `server/sessions/fleet_orchestrator.py:1507-1592` (`push_credentials`)
- Modify: `server/sessions/remote.py:1906-1930` (`DaemonClient.creds_sync`)
- Modify: `server/ipc/creds_rpc.py`
- Test: `server/tests/test_store_view_publish.py` (create), extend `server/tests/test_creds_broker_transport.py`

**Interfaces:**
- Produces in `store_view_publish.py`: `build_store_view() -> dict` (the six VIEW_KEYS read from the primary's files; `claude_json` only for accounts in the manifest; `ledger` = `read_ledger()["accounts"]`), `scan_view_for_secrets(view: Mapping) -> list[str]` (key paths that failed: `account_registry.assert_no_secrets` over `manifest`/`config`/`ledger`/`mcp_clients`, caught and turned into paths; for `claude_json`/`claude_shared` a walk of string values matching `re.compile(r"sk-ant-|^Bearer |^eyJ[A-Za-z0-9_-]{10,}\.")`), `SECRET_VALUE_RE` exported for tests.
- `DaemonClient.creds_sync(..., store_view: dict | None = None, ledger_acked_seq: int | None = None)` — both on the wire only when not None.
- `push_credentials`: builds the view once per tick (`asyncio.to_thread`), computes `digest = store_view.digest(view)`, keeps `self._store_digests: dict[str, str]` (last acked digest per host) and `self._ledger_seqs = runner_ledger_seqs.load()` (loaded once at first push). Per host: send `store_view={**view, "digest": digest}` iff `self._store_digests.get(host) != digest`; send `ledger_acked_seq=self._ledger_seqs.get(host)` when present. On reply: `res.get("store_digest")` → `self._store_digests[host]`; `res.get("ledger_deltas")` (a list) → `await asyncio.to_thread(self._apply_runner_deltas, host, deltas)` which runs `ledger.apply_runner_deltas` inside `locked_ledger()` with `claude_authority.current_generations(names)` and `after_seq=self._ledger_seqs.get(host, 0)`, then stores and `runner_ledger_seqs.save`s the highest seq, logging `fleet.creds_sync host=%s ledger_deltas applied=%d skipped_seq=%d ignored_field=%d stale_generation=%d` at INFO (WARNING when `ignored_field > 0`). A view scan failure: `log.warning("fleet.creds_sync store view withheld: secret-shaped values at %s", paths)` and no `store_view` this tick. An unreadable store: `log.warning("fleet.creds_sync store view unreadable; pushing envelopes only", exc_info=True)`.
- `creds_sync` handler: if `"store_view" in p` and it is a dict: `digest = await to_thread(runner_store_view().sync, view, lease_s, primary=str(p.get("primary", "")))`; `files = await to_thread(runner_store_view().materialize, replay=runner_journal().replay)`; `log.info("runner store view materialized files=%d", len(files))` when files. If `"ledger_acked_seq" in p`: `runner_journal().ack(int(...))`. Then **after** the existing MCP block (so `sync_local_dirs` sees a local, materialized tree): `held = runner_store_view().held_digest()`; `res["store_digest"] = held` when not None; `pending = runner_journal().pending()`; `res["ledger_deltas"] = pending` when non-empty.
- The edge also sends `primary=socket.gethostname()` beside `store_view` for the sentinel.
- Every test that touches `runner_store_view()`, `runner_journal()` or `runner_store()` sets `VIBERPIT_CLAUDE_CREDS_DIR` to a tmp dir and calls the matching `reset_*` helper first.

- [ ] **Step 1: Write the failing tests**

```python
# server/tests/test_store_view_publish.py
import json
from tests.helpers import temp_env

def test_build_store_view_reads_the_primary_files_for_manifest_accounts_only():
    with temp_env():
        from viberpit import paths, account_registry, ledger
        from server.sessions import store_view_publish as pub
        account_registry.register_account("a", "anthropic")
        (paths.ensure_root() / "store").mkdir(exist_ok=True)
        paths.store_claude_json_path("a").write_text(json.dumps({"userID": "u"}))
        paths.store_claude_json_path("orphan").write_text("{}")
        paths.shared_claude_json_path().write_text(json.dumps({"mcpServers": {"x": {}}}))
        with ledger.locked_ledger() as led: ledger.set_status(led, "a", "ok")
        view = pub.build_store_view()
        assert set(view) == set(pub.VIEW_KEYS)
        assert set(view["claude_json"]) == {"a"} and view["ledger"]["a"]["status"] == "ok"
        assert view["claude_shared"]["mcpServers"] == {"x": {}}

def test_scan_flags_secret_shaped_values_but_not_token_like_keys():
    from server.sessions import store_view_publish as pub
    clean = {"manifest": {"accounts": {}}, "config": {}, "ledger": {}, "mcp_clients": {},
             "claude_json": {"a": {"claudeCodeFirstTokenDate": "2026", "cached": {"maxTokens": 4}}},
             "claude_shared": {}}
    assert pub.scan_view_for_secrets(clean) == []
    dirty = dict(clean, claude_json={"a": {"mcpServers": {"s": {"headers": {"Authorization": "Bearer abc"}}}}})
    assert pub.scan_view_for_secrets(dirty) == ["claude_json.a.mcpServers.s.headers.Authorization"]
    leaked = dict(clean, ledger={"a": {"refreshToken": "x"}})
    assert pub.scan_view_for_secrets(leaked)  # key-marker scan still covers the store files
```

Extend `server/tests/test_creds_broker_transport.py` (use its `_Router`/`_Runner`; `_Runner.creds_sync` records `kw`, and gets an `extra` reply dict param that it merges into its reply):

```python
def test_push_sends_the_store_view_only_when_the_digest_differs(monkeypatch):
    # first push: store_view on the wire with a digest; runner acks that digest;
    # second push: no store_view kw; a changed file → third push carries it again
def test_push_without_a_readable_view_still_pushes_envelopes(monkeypatch, caplog):
    # build_store_view raises → envelopes sent, "store view unreadable" in caplog
def test_push_withholds_a_view_with_secret_shaped_values(monkeypatch, caplog):
def test_push_applies_runner_ledger_deltas_and_acks_the_seq(monkeypatch, tmp_path):
    # runner replies ledger_deltas=[{seq:1, field:"reservationUntil", value:9.0, …}];
    # primary ledger has it; next push carries ledger_acked_seq=1; runner_ledger_seqs.load()=={"r": 1}
def test_a_runner_without_store_fields_leaves_the_edge_as_before(monkeypatch):
def test_creds_sync_rpc_materializes_the_view_and_returns_digest_and_deltas(tmp_path, monkeypatch):
    # VIBERPIT_HOME=tmp root, VIBERPIT_CLAUDE_CREDS_DIR, VIBERPIT_DAEMON_ROLE=worker; call the handler
    # with store_view → accounts.json exists, res["store_digest"] set, no ledger_deltas key when
    # the journal is empty; then a locked_ledger write → next call returns ledger_deltas; then a
    # call with ledger_acked_seq → the journal is empty again
def test_creds_sync_rpc_without_store_view_is_unchanged(tmp_path, monkeypatch):
    # exactly {"acks": …} as today; materialized files from an earlier call untouched (Review Focus 1)
def test_creds_sync_rpc_replays_pending_journal_over_the_view(tmp_path, monkeypatch):
    # Review Focus 2
```

- [ ] **Step 2: Run to verify they fail** — Expected: `ModuleNotFoundError: server.sessions.store_view_publish` and `TypeError: creds_sync() got an unexpected keyword argument 'store_view'`.

- [ ] **Step 3: Implement** the four files. Extend `push_credentials`'s docstring with one paragraph for the view and the deltas; extend `creds_rpc.py`'s module docstring likewise. Keep `_one(name)` passing per-host kwargs (view only for hosts whose digest differs).

- [ ] **Step 4: Run** `server/tests/test_creds_broker_transport.py server/tests/test_store_view_publish.py server/tests/test_runner_mcp_view.py server/tests/test_creds_push_unreachable_debounce.py` — Expected: PASS.

- [ ] **Step 5: Commit** — `feat(creds-sync): digest-gated store view down, ledger deltas back`

---

### Task 6: Worker launch and usage paths stop reading the mount

**Files:**
- Modify: `src/viberpit/accounts.py` (`usage_for` worker branch ~`:589-611`, `sync_back` ~`:929-961`, `_anthropic_account_names` `:166-178`)
- Modify: `server/sessions/account_auth.py:86-95` (`oauth_launch_env`)
- Test: extend `tests/test_refresh_authority.py`, `server/tests/test_account_auth_env.py`, `server/tests/test_sync_back.py`

**Interfaces:**
- `usage_for(name, allow_refresh=…)` on a worker (`fleet_role.is_worker()`), Anthropic provider: returns `ledger.last_recorded_usage(led, name)` from `locked_ledger()` (no TTL), never calls `sync_back`, `read_credentials(slot_path)` or `oauth.fetch_usage`. The `_dead_accounts` check and the Copilot/OpenAI branch stay above it untouched.
- `sync_back(name)` returns at once on any worker (not only when `runner_uses_envelope`): a worker has no slot to write. Docstring: one line why.
- `_anthropic_account_names()` on a worker returns the Anthropic accounts of `account_registry.load_manifest()` (the on-disk snapshot, **not** `all_entries()`/`ensure_manifest()`, whose in-memory filesystem discovery would count a stray slot), since a worker's `store/` holds no slots and the manifest alone defines the account set (spec §2). Primary behaviour unchanged.
- `oauth_launch_env(account)` on a worker: envelope token or `({}, LAUNCH_CFG)`; never `crypto.read_oauth_token`. The non-worker path is unchanged.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_refresh_authority.py (append)
def test_worker_usage_for_serves_the_last_recorded_sample_without_fetching(monkeypatch):
    with temp_env():
        monkeypatch.setenv("VIBERPIT_DAEMON_ROLE", "worker")
        from viberpit import accounts, ledger, oauth
        from datetime import datetime, timezone, timedelta
        old = datetime.now(timezone.utc) - timedelta(hours=1)        # far past the 60 s TTL
        with ledger.locked_ledger() as led: ledger.record_usage(led, "a", usage(session=33.0), old)
        monkeypatch.setattr(oauth, "fetch_usage", lambda *a, **k: (_ for _ in ()).throw(AssertionError("fetched")))
        monkeypatch.setattr(accounts, "sync_back", lambda n: (_ for _ in ()).throw(AssertionError("sync_back")))
        got = accounts.usage_for("a", allow_refresh=False)
        assert got.window("session").used_pct == 33.0

def test_worker_account_names_come_from_the_manifest_not_the_store(monkeypatch):
    with temp_env():
        from viberpit import accounts, account_registry, paths
        account_registry.register_account("m", "anthropic")          # as the primary (manifest writer)
        account_registry.register_account("c", "openai", engine="codex")
        (paths.ensure_root() / "store").mkdir(exist_ok=True)
        paths.slot_path("stray").write_text("{}")                     # a slot a worker must not count
        monkeypatch.setenv("VIBERPIT_DAEMON_ROLE", "worker")
        assert accounts._anthropic_account_names() == ["m"]

def test_worker_sync_back_is_a_no_op_even_without_an_envelope(monkeypatch):
    with temp_env():
        monkeypatch.setenv("VIBERPIT_DAEMON_ROLE", "worker")
        from viberpit import accounts, paths
        accounts.sync_back("a")
        assert not paths.slot_path("a").exists()
```

```python
# server/tests/test_account_auth_env.py (append)
def test_worker_never_falls_back_to_the_setup_token_file(monkeypatch, tmp_path):
    monkeypatch.setenv("VIBERPIT_DAEMON_ROLE", "worker")
    monkeypatch.setenv("VIBERPIT_CLAUDE_CREDS_DIR", str(tmp_path))
    from viberpit import credential_envelope as ce, crypto
    from server.sessions import account_auth
    ce.reset_runner_store()
    monkeypatch.setattr(crypto, "read_oauth_token", lambda a: (_ for _ in ()).throw(AssertionError("read oat")))
    assert account_auth.oauth_launch_env("a") == ({}, account_auth.LAUNCH_CFG)   # Review Focus 4
```

(`usage` helper is `tests.helpers.usage`. Register the account's manifest entry in the first test if `usage_for` resolves the provider through the manifest — `account_registry.register_account("a", "anthropic")` on a primary before switching the env to worker.)

- [ ] **Step 2: Run to verify they fail** — Expected: the first raises `AssertionError("sync_back")`; the third leaves a slot file or raises; the env test raises `AssertionError("read oat")`.

- [ ] **Step 3: Implement** the four changes. In `usage_for`, the worker branch goes right after the `_dead_accounts` check: `if fleet_role.is_worker(): with ledger.locked_ledger() as led: return ledger.last_recorded_usage(led, name)` with a comment citing spec §6.

- [ ] **Step 4: Run** `tests/test_refresh_authority.py tests/test_refresh_guard.py tests/test_accounts*.py server/tests/test_account_auth_env.py server/tests/test_sync_back.py server/tests/test_orchestrator_token_refresh.py server/tests/test_process_quota.py` — Expected: PASS. If an existing test asserted the old worker fetch (`test_worker_usage_for_still_fetches_with_a_fresh_slot`), rewrite it to assert the new contract and say so in the commit body.

- [ ] **Step 5: Commit** — `feat(accounts): a worker launches from envelopes only and serves the primary's usage`

---

### Task 7: Clear the worker's MCP needs-auth caches on push

**Files:**
- Modify: `src/viberpit/mcp_view_store.py` (`McpViewStore.sync` returns the changed keys)
- Modify: `server/ipc/runner_mcp.py` (`sync_local_dirs`)
- Modify: `server/ipc/creds_rpc.py` (pass changed keys through)
- Test: extend `tests/test_mcp_view_store.py`, `server/tests/test_runner_mcp_view.py`

**Interfaces:**
- `McpViewStore.sync(bundles, drop) -> frozenset[str]`: the keys whose public view changed or that are newly dropped (empty when nothing changed). Callers that used the bool truthiness keep working (`if changed:`); update the one in `creds_rpc.py`.
- `runner_mcp.sync_local_dirs(*, mounts=None, changed_keys: Iterable[str] = ()) -> dict`: after the publish, for every server name in `{short_name(k) for k in changed_keys}` (`server.mcp_auth.short_name`) call `server.mcp_auth.clear_needs_auth_cache(server)`; log `runner mcp view cleared needs-auth cache servers=%s dirs=%d` at INFO when any dir was cleared.

- [ ] **Step 1: Write the failing tests**

```python
# server/tests/test_runner_mcp_view.py (append; reuse the `home` fixture and the local-dir setup of
# test_view_is_published_into_local_dirs)
def test_needs_auth_cache_is_cleared_for_arrived_and_dropped_servers(home, monkeypatch):
    # cfg/a/mcp-needs-auth-cache.json = {"railway|abc": {...}, "other|def": {...}}
    # push a view holding key "railway|abc" and drop ["other|def"] → both entries gone
    # a second identical push changes nothing → the cache file is not rewritten (mtime equal)
```

```python
# tests/test_mcp_view_store.py (append)
def test_sync_returns_the_changed_keys(tmp_path):
    # first sync of {k1, k2} → {"k1","k2"}; same again → frozenset(); k2 token changes → {"k2"};
    # drop=["k1"] → {"k1"}
```

- [ ] **Step 2: Run to verify they fail** — Expected: `TypeError: sync_local_dirs() got an unexpected keyword argument 'changed_keys'` / the returned bool is not a set.

- [ ] **Step 3: Implement.** `clear_needs_auth_cache` already walks `cfg_root()`, which on a cut-over worker is the local tree; import it inside the function (server → server import is fine; `runner_mcp` already lives in `server/ipc`).

- [ ] **Step 4: Run** `tests/test_mcp_view_store.py tests/test_creds_mcp_refresh.py server/tests/test_runner_mcp_view.py server/tests/test_creds_broker_transport.py server/tests/test_mcp_auth_routes.py` — Expected: PASS.

- [ ] **Step 5: Commit** — `fix(runner-mcp): clear the worker's needs-auth caches when a bundle arrives or is dropped`

---

### Task 8: Boot materializes the cached view before resuming sessions

**Files:**
- Modify: `server/ipc/serve.py:153-180` (`_await_creds_lease` neighbourhood)
- Test: `server/tests/test_daemon_boot_store_view.py` (create)

**Interfaces:**
- Produces: `serve.boot_materialize_store_view() -> int` — on a worker, when `runner_store_view().view()` is not None: `materialize(replay=runner_journal().replay)` and return the file count, logging `daemon boot: runner store view materialized files=%d age_s=%.0f`; returns 0 and logs nothing on a primary or when no cache exists. Called synchronously (it is file IO on a local disk at boot, before any session) right before `_await_creds_lease` in the boot path. The sentinel's `primary` is the one `sync()` stored (Task 2).

- [ ] **Step 1: Write the failing test**

```python
# server/tests/test_daemon_boot_store_view.py
def test_boot_materializes_the_cached_view_on_a_worker(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBERPIT_HOME", str(tmp_path / "root"))
    monkeypatch.setenv("VIBERPIT_CLAUDE_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.setenv("VIBERPIT_DAEMON_ROLE", "worker")
    from viberpit import store_view as sv, paths
    sv.reset_runner_store_view()
    sv.runner_store_view().sync(VIEW, lease_s=60, primary="thready")   # VIEW as in tests/test_store_view.py
    from server.ipc import serve
    assert serve.boot_materialize_store_view() >= 3
    assert paths.accounts_manifest_path().is_file()

def test_boot_is_a_no_op_on_the_primary_or_without_a_cache(tmp_path, monkeypatch):
    ...  # returns 0 both ways; no files created under VIBERPIT_HOME
```

- [ ] **Step 2: Run to verify it fails** — Expected: `AttributeError: module 'server.ipc.serve' has no attribute 'boot_materialize_store_view'`.

- [ ] **Step 3: Implement** and wire the call into the boot path next to `_await_creds_lease`.

- [ ] **Step 4: Run** the new test plus `server/tests/test_ipc_entrypoint.py` and `tests/test_store_view.py` — Expected: PASS.

- [ ] **Step 5: Commit** — `feat(daemon): materialize the cached store view at boot`

---

### Task 9: Deploy, runbook and spec updates for the cutover

**Files:**
- Modify: `docs/runbooks/rocky-session-host.md` (§1 table rows for `~/.claude-accounts`, §4.0, the remount recipe in §4)
- Modify: `deploy/README.md` § "Remote mounts"
- Modify: `docs/superpowers/specs/2026-10-02-claude-credential-broker-design.md` (Acceptance: tick "Rocky runs sessions with `~/.claude-accounts` unmounted" as *code shipped; cutover per runbook §4.0*)
- Modify: `docs/superpowers/specs/2026-12-07-runner-local-account-store-design.md` (status line → approved 2026-12-07; attachments and host scope → decided)
- Test: `server/tests/test_mounts_unit.py` (add one test), existing docs tests if any (`grep -rl rocky-session-host server/tests`)

**Interfaces:** none (docs + one test).

- [ ] **Step 1: Write the failing test**

```python
# server/tests/test_mounts_unit.py (append)
def test_mount_script_honours_a_path_list_without_the_account_store(tmp_path):
    """The cutover (runbook §4.0) drops /home/tony/.claude-accounts from VIBERPIT_MOUNT_PATHS in the
    host drop-in; the script must then never call sshfs for it and must not fail the unit."""
    # run the script with the stub sshfs the other tests use, VIBERPIT_MOUNT_PATHS="/home/tony/.claude /mnt/hdd-storage",
    # VIBERPIT_MOUNT_COHERENT_PATHS="" → stub log has no .claude-accounts line, exit 0
```

- [ ] **Step 2: Run to verify** — Expected: PASS already if the script is env-driven (it is: `PATHS="${VIBERPIT_MOUNT_PATHS:-…}"`); keep the test as the pin. If it fails, fix the script, not the test.

- [ ] **Step 3: Write the docs**

Runbook §4.0 gets the spec's §7 procedure verbatim (steps 1–6, precondition, rollback), the verification lines, and the new log lines to look for (`runner store view materialized`, `ledger journal appended`, `fleet.creds_sync host=rocky ledger_deltas applied`). The §4 remount recipe keeps only the `~/.claude` mount; the `~/.claude-accounts` line moves to the rollback step. §1 table row for `~/.claude-accounts` on the worker column: "local directory materialized from the primary's `creds_sync` push (store view); sshfs only before the cutover". `deploy/README.md` § Remote mounts: one paragraph that the account store is no longer a mounted path after the cutover and that `require-mounts.conf` stays for `~/.claude`. Add the worker daemon env line `VIBERPIT_ARCHIVE_HOME=/mnt/hdd-storage/ccswitch-archives` to the cutover (the local root has no `archive` symlink).

- [ ] **Step 4: Run** `server/tests/test_mounts_unit.py` and `python scripts/brand_ratchet.py` — Expected: PASS (no new `ccswitch` spellings; the `ccswitch-archives` path is an existing host path already claimed — if the ratchet flags it, cite the existing entry instead of adding one).

- [ ] **Step 5: Commit** — `docs(rocky): cutover procedure for the runner-local account store`

---

### Task 10: Full gate, live pre-check, PR

**Files:** none new.

- [ ] **Step 1: Four-step gate** (Global Constraints), server suite in the background with output tee'd to the session scratch dir. Expected: all green; the known rocky baseline reds (memory: rocky full-suite-only failures) re-run alone and pass.
- [ ] **Step 2: Live pre-check on this host (rocky, mount still present).** From the branch, with the daemon untouched: `PYTHONPATH=$PWD/src /home/tony/GitHub/viberpit/.venv/bin/python -c "from server.ipc import runner_mcp; print(runner_mcp.owns_account_dirs())"` → `False`; `findmnt -T ~/.claude-accounts` still sshfs; no `.runner-view` under `~/.claude-accounts`. This proves nothing in the branch writes a mounted tree on import.
- [ ] **Step 3: PR.** Branch `feat/runner-local-account-store` off `origin/master`; body cites the spec and plan, lists the cutover as an operator step after deploy, and ends with `Refs #3336 (left-open: awaiting_deploy_or_condition — cutover on a quiet rocky per runbook §4.0, then dobby after a soak)` plus the Claude Code trailer. Non-draft; `gh pr merge <#> --squash --auto`.
