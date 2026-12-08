# Attachments Over the Daemon RPC Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Attachment bytes reach the daemon that runs a prompt and the edge that serves an artifact over the daemon RPC, so pasted images and shared artifacts work once a worker's `~/.claude-accounts` is local; unreferenced attachment files are swept on every host.

**Architecture:** Two new daemon RPCs (`attachment_put`, `attachment_bytes`) in `server/ipc/attachments_rpc.py`, both verifying sha256 and media type before touching disk. The edge (`FleetOrchestrator`) pushes bytes to the owning host before it forwards a `send_prompt`, before each `create_session` attempt in `_dispatch`, and before nudging a host in `drain_queue_once`; a failed push refuses the prompt with a typed `AttachmentUnreachable` that the WebSocket bridge turns into `promptRejected` (reason `ATTACHMENT_UNREACHABLE`) and the HTTP prompt route into a 409. `serve_attachment` pulls a missing file from the session's host, then every other reachable worker, caches it with `write_content`, and serves. `attachments.sweep_unreferenced_files` runs hourly in every daemon and once at edge startup.

**Tech Stack:** Python 3.12/3.14, FastAPI, SQLAlchemy (shared Postgres; SQLite in tests), existing daemon RPC (`server/ipc/daemon.py:register_rpc`, `server/ipc/client.py:DaemonError`), pytest; one web copy string (TypeScript, vitest).

**Spec:** `docs/superpowers/specs/2026-12-08-attachments-over-rpc-design.md` (approved 2026-12-08).

## Global Constraints

- `attachments.write_content` stays THE write path, `resolve_and_bind` THE binding path, `_unlink_if_unreferenced` THE delete rule (constitution VI). No parallel copies.
- Limits reused verbatim: `attachments.MAX_BYTES` (10 MB) per attachment, `MAX_PER_MESSAGE` (5). Any received blob over `MAX_BYTES` is refused.
- Every received blob is verified before it lands: size ≤ `MAX_BYTES`, `sniff_media_type(head)` equals the declared type (or the type is in `_DECLARED_ONLY`), recomputed sha256 equals the declared one. A file is never written under a name derived from unverified input.
- `attachment_bytes` validates `sha256` is exactly 64 lowercase hex chars and `media_type` is a key of `_EXT` before building any path.
- Workers never call the edge. Everything is edge-initiated. No new wire field or file carries a credential.
- A daemon that does not know an RPC answers `DaemonError` with `err_type == "UnknownMethod"` (`server/ipc/daemon.py:374`); that, and only that, is the "unsupported daemon" signal. `DaemonUnavailable` is a transport failure.
- Owner decision: a push that fails refuses the prompt before anything is sent; reasons are `no_local_file`, `unsupported_daemon`, `put_refused:<code>`, `transport`. Nothing is sent without its attachments.
- The primary's daemon shares the edge's filesystem: no push when the target host is `self._primary`; the pull looks locally first.
- Logs carry attachment ids, shas, hosts and byte counts, never content. Log lines are exactly those in spec §6.
- Wire compatibility: old edge/new daemon and new edge/old daemon both keep today's behaviour.
- Test commands: server `env -u VIBERPIT_DAEMON_ROLE -u VIBERPIT_SESSIOND_CLIENT_CERT -u VIBERPIT_SESSIOND_CLIENT_KEY PYTHONPATH=$PWD/src /home/tony/GitHub/viberpit/.venv/bin/python -m pytest server/tests/<file> -q`; web (in `web/`, node_modules symlinked from the main checkout): `npm run typecheck`, `npm run lint`, `npm run test`. Before the PR: `ruff check src/ server/`, `mypy server/ --ignore-missing-imports`, `pytest tests/`, `pytest server/tests/ -n 4 --dist loadfile --timeout=300` (background, tee'd; never two full runs at once), plus the web scripts. Pipelines through `tee | tail` hide the exit code: grep the log for `failed`/` error: `.
- Commit messages end with `Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>`; write them to a file and pass `-F`. Never use bare `git stash`.

## Review Focus

1. A prompt carrying a `text/csv` or `application/json` attachment (no magic bytes) must still push and land: `verify_blob` must accept `_DECLARED_ONLY` types without sniffing. Test in Task 1.
2. A pulled blob whose bytes do not match the row's sha (a corrupt or substituted file on the worker) must never be served or written under that sha. Test in Task 6.
3. A session moved from host A to B before its first prompt: the push must target B (the current host), not A. Test in Task 4.
4. An old daemon (unknown method) must refuse the prompt with a clear reason, never crash the turn or auto-file an error. Test in Task 4 and Task 5.
5. The sweep must never remove a file that a row on any session still references, nor one younger than the grace (an upload whose row is being inserted). Test in Task 1.

---

### Task 1: Verification and sweep primitives in `attachments.py`

**Files:**
- Modify: `server/sessions/attachments.py`
- Test: `server/tests/test_attachments.py` (append)

**Interfaces:**
- Produces: `class AttachmentRefused(Exception)` with `.code: str` (one of `attachment_too_large`, `attachment_type_mismatch`, `attachment_sha_mismatch`, `attachment_bad_name`) and `.message`.
- Produces: `verify_blob(data: bytes, media_type: str, sha256: str) -> None` — raises `AttachmentRefused`: `attachment_too_large` when `len(data) > MAX_BYTES`; `attachment_bad_name` when `media_type not in _EXT` or `sha256` is not 64 lowercase hex; `attachment_type_mismatch` when `media_type not in _DECLARED_ONLY and sniff_media_type(data[:16]) != media_type`; `attachment_sha_mismatch` when `hashlib.sha256(data).hexdigest() != sha256`.
- Produces: `is_sha256(value: str) -> bool` (64 lowercase hex).
- Produces: `async sweep_unreferenced_files(db, *, older_than_seconds: int = 86400, now: float | None = None) -> int` — lists `attachments_dir()` entries whose name is `<sha>.<ext>` with `ext in _EXT.values()`, skips files with mtime newer than `now - older_than_seconds`, queries `Attachment.sha256 IN (...)` in chunks of 500, unlinks files whose sha has no row, returns the count. Missing dir → 0. Never raises on a single unlink failure (OSError → skip, DEBUG log).

- [ ] **Step 1: Write the failing tests**

```python
# server/tests/test_attachments.py (append)
import hashlib, os, time
import pytest
from server.sessions import attachments as A

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16

def _sha(b): return hashlib.sha256(b).hexdigest()

def test_verify_blob_accepts_a_matching_png():
    A.verify_blob(PNG, "image/png", _sha(PNG))  # no raise

@pytest.mark.parametrize("data,mt,sha,code", [
    (b"x" * (A.MAX_BYTES + 1), "image/png", "0" * 64, "attachment_too_large"),
    (PNG, "image/bmp", _sha(PNG), "attachment_bad_name"),
    (PNG, "image/png", "zz" * 32, "attachment_bad_name"),
    (PNG, "image/jpeg", _sha(PNG), "attachment_type_mismatch"),
    (PNG, "image/png", "0" * 64, "attachment_sha_mismatch"),
])
def test_verify_blob_refuses_with_a_code(data, mt, sha, code):
    with pytest.raises(A.AttachmentRefused) as ei:
        A.verify_blob(data, mt, sha)
    assert ei.value.code == code

def test_verify_blob_accepts_declared_only_types_without_magic():   # Review Focus 1
    data = b"a,b\n1,2\n"
    A.verify_blob(data, "text/csv", _sha(data))

@pytest.mark.asyncio
async def test_sweep_removes_only_old_unreferenced_files(isolated_db, tmp_path, monkeypatch):  # Review Focus 5
    monkeypatch.setenv("VIBERPIT_HOME", str(tmp_path))
    d = A.paths.attachments_dir(); d.mkdir(parents=True)
    old = time.time() - 2 * 86400
    ref = d / f"{_sha(b'ref')}.png"; ref.write_bytes(b"ref"); os.utime(ref, (old, old))
    orphan = d / f"{_sha(b'orphan')}.png"; orphan.write_bytes(b"orphan"); os.utime(orphan, (old, old))
    young = d / f"{_sha(b'young')}.png"; young.write_bytes(b"young")           # fresh mtime
    stray = d / "not-a-sha.png"; stray.write_bytes(b"x"); os.utime(stray, (old, old))
    async with isolated_db() as db:
        db.add(A.Attachment(session_id="s-other", media_type="image/png", filename="r.png",
                            byte_size=3, sha256=_sha(b"ref"), uploaded_by="u"))
        await db.commit()
        assert await A.sweep_unreferenced_files(db) == 1
    assert ref.exists() and young.exists() and stray.exists() and not orphan.exists()
```

(`isolated_db` is the canonical temp-DB fixture in `server/tests/conftest.py`; adapt the `Attachment(...)` kwargs to the model's NOT NULL columns.)

- [ ] **Step 2: Run to verify they fail**

Run: `… -m pytest server/tests/test_attachments.py -q`
Expected: FAIL — `AttributeError: module 'server.sessions.attachments' has no attribute 'verify_blob'`.

- [ ] **Step 3: Implement** the four items in `server/sessions/attachments.py` (keep `_EXT`, `MAX_BYTES`, `sniff_media_type`, `_DECLARED_ONLY` as the single sources). Extend the module docstring with one paragraph on cross-host transport and the sweep.

- [ ] **Step 4: Run** `server/tests/test_attachments.py server/tests/test_attachments_api.py` — Expected: PASS.

- [ ] **Step 5: Commit** — `feat(attachments): verify_blob and the reference-aware unreferenced-file sweep`

---

### Task 2: Daemon RPCs `attachment_put` / `attachment_bytes`

**Files:**
- Create: `server/ipc/attachments_rpc.py`
- Modify: `server/ipc/serve.py` (register next to `register_creds(app)`)
- Test: `server/tests/test_attachments_rpc.py` (create)

**Interfaces:**
- Consumes: Task 1's `verify_blob`, `is_sha256`, `AttachmentRefused`; `attachments.write_content`, `storage_path`, `_EXT`, `MAX_BYTES`; `server/ipc/daemon.register_rpc`.
- Produces: `register_attachments(app: FastAPI) -> None` registering:
  - `attachment_put(params)`: `params = {"sha256", "media_type", "data_b64"}` → base64-decode (`binascii.Error` → `AttachmentRefused("attachment_bad_name")`), `verify_blob`, `await asyncio.to_thread(write_content, data, media_type, sha256=sha)` → `{"stored": <bool: file did not exist before>}`. An `AttachmentRefused` is raised out of the handler so `daemon.py` encodes it as an RPC error whose `type` is `AttachmentRefused` and whose `error_data` carries `{"code": …}` (set `exc.error_data = {"code": exc.code}` on the exception class, the pattern `daemon.py` ~L380-395 already honours); the daemon logs it at INFO (`attachments.put refused sha=%s code=%s`).
  - `attachment_bytes(params)`: validates `is_sha256(sha256)` and `media_type in _EXT` (else `AttachmentRefused("attachment_bad_name")`), then `p = storage_path(...)`; returns `None` when `p` is missing or `p.stat().st_size > MAX_BYTES`, else `{"data_b64": base64 of the file}` read in a thread.
- The RPC error type for refusals is reconstructed on the client in Task 3.

- [ ] **Step 1: Write the failing tests**

```python
# server/tests/test_attachments_rpc.py
import asyncio, base64, hashlib
import pytest
from server.ipc.attachments_rpc import register_attachments
from server.sessions import attachments as A

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
SHA = hashlib.sha256(PNG).hexdigest()

class _App:
    class state: rpc: dict = {}

@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBERPIT_HOME", str(tmp_path))
    a = _App(); a.state.rpc = {}; register_attachments(a); return a

def test_put_lands_a_verified_blob_once(app):
    put = app.state.rpc["attachment_put"]
    p = {"sha256": SHA, "media_type": "image/png", "data_b64": base64.b64encode(PNG).decode()}
    assert asyncio.run(put(p)) == {"stored": True}
    assert A.storage_path(SHA, "image/png").read_bytes() == PNG
    assert asyncio.run(put(p)) == {"stored": False}

@pytest.mark.parametrize("bad,code", [
    ({"sha256": "0" * 64}, "attachment_sha_mismatch"),
    ({"media_type": "image/jpeg"}, "attachment_type_mismatch"),
    ({"data_b64": "@@@"}, "attachment_bad_name"),
])
def test_put_refuses_with_a_typed_error_and_writes_nothing(app, bad, code):
    put = app.state.rpc["attachment_put"]
    p = {"sha256": SHA, "media_type": "image/png", "data_b64": base64.b64encode(PNG).decode(), **bad}
    with pytest.raises(A.AttachmentRefused) as ei:
        asyncio.run(put(p))
    assert ei.value.code == code and ei.value.error_data == {"code": code}
    assert not any(A.paths.attachments_dir().glob("*")) if A.paths.attachments_dir().exists() else True

def test_bytes_returns_the_local_file_or_none(app):
    get = app.state.rpc["attachment_bytes"]
    assert asyncio.run(get({"sha256": SHA, "media_type": "image/png"})) is None
    A.write_content(PNG, "image/png", sha256=SHA)
    assert base64.b64decode(asyncio.run(get({"sha256": SHA, "media_type": "image/png"}))["data_b64"]) == PNG

def test_bytes_never_builds_a_path_from_a_non_sha(app):
    get = app.state.rpc["attachment_bytes"]
    with pytest.raises(A.AttachmentRefused):
        asyncio.run(get({"sha256": "../../etc/passwd", "media_type": "image/png"}))
    with pytest.raises(A.AttachmentRefused):
        asyncio.run(get({"sha256": SHA, "media_type": "../x"}))
```

- [ ] **Step 2: Run to verify they fail** — Expected: `ModuleNotFoundError: server.ipc.attachments_rpc`.

- [ ] **Step 3: Implement** the module (mirror `server/ipc/creds_rpc.py`'s shape and docstring style) and the `register_attachments(app)` call in `serve.py` beside `register_creds(app)`.

- [ ] **Step 4: Run** `server/tests/test_attachments_rpc.py server/tests/test_ipc_serve.py` — Expected: PASS.

- [ ] **Step 5: Commit** — `feat(ipc): attachment_put / attachment_bytes daemon RPCs with sha and type verification`

---

### Task 3: Client methods and the typed refusal

**Files:**
- Modify: `server/sessions/remote.py` (`RemoteOrchestrator`)
- Modify: `server/ipc/client.py` (reconstruct `AttachmentRefused` from `err_type == "AttachmentRefused"` in the typed-error map next to `AllAccountsBusy`/`PreflightFailed`)
- Create: `server/sessions/attachment_transport.py`
- Test: `server/tests/test_attachment_transport.py` (create)

**Interfaces:**
- Produces on `RemoteOrchestrator`: `async attachment_put(self, session_id: str, *, sha256: str, media_type: str, data_b64: str) -> dict` → `self._client.call("attachment_put", sha256=…, media_type=…, data_b64=…)` (session_id is routing only, not sent); `async attachment_bytes(self, session_id: str, *, sha256: str, media_type: str) -> dict | None`.
- Produces in `attachment_transport.py`:
  - `class AttachmentUnreachable(Exception)` with `.code = "attachment_unreachable"`, `.reason: str` (one of `no_local_file`, `unsupported_daemon`, `put_refused:<code>`, `transport`), `.attachment_id: str`, `.host: str`, `.filename: str`, and `str(exc) == f"attachment {filename} could not reach the session host {host}"`.
  - `PUSH_TTL_S = 86400.0`, `PUSH_CACHE_MAX = 4096`.
  - `class PushLedger`: `seen(host, sha, now) -> bool`, `mark(host, sha, now)`, `forget_host(host)`; TTL + size cap.
  - `async push_attachments(target, host: str, ids: list[str], *, ledger: PushLedger, primary: str, log_throttle) -> None` — `target` has `.attachment_put(session_id, *, sha256, media_type, data_b64)`; loads rows via `db_session()` (ids not found are skipped, as `resolve_and_bind` skips them; ids capped at `MAX_PER_MESSAGE`); skips when `host == primary`; for each row not `seen`: read `storage_path`, base64, call `attachment_put`; on success `mark`. Failure mapping: missing local file → `AttachmentUnreachable(reason="no_local_file")`; `DaemonError` with `err_type == "UnknownMethod"` → `reason="unsupported_daemon"` (and `log_throttled(...)` WARNING `attachments.push_unsupported host=%s` once per 5 min per host); `AttachmentRefused` → `reason=f"put_refused:{code}"`; `DaemonUnavailable`/other `DaemonError` → `reason="transport"`. Every failure also logs WARNING `attachments.push_failed host=%s id=%s reason=%s`; success logs INFO `attachments.pushed host=%s id=%s bytes=%d`.
  - `async pull_attachment(targets: list[tuple[str, object]], *, sha256: str, media_type: str) -> bytes | None` — tries each `(host, orch)` in order: `orch.attachment_bytes("", sha256=…, media_type=…)`; `None`/`UnknownMethod`/`DaemonUnavailable` → next host (INFO `attachments.pull_failed host=%s id=%s reason=%s` with id passed by the caller); on data: base64-decode and `verify_blob` (a mismatch → skip that host with WARNING, try next); returns the first verified bytes, logging INFO `attachments.pulled host=%s sha=%s bytes=%d`.

- [ ] **Step 1: Write the failing tests** (fake `target` objects recording calls; `isolated_db` rows; `tmp_path` as `VIBERPIT_HOME`)

```python
# server/tests/test_attachment_transport.py
# test_push_sends_each_new_attachment_once_and_remembers_it
#   two ids, one row each, target records 2 puts; second call records 0 more
# test_push_skips_the_primary_host
# test_push_refuses_when_the_local_file_is_missing            -> AttachmentUnreachable(reason="no_local_file"), filename in str(exc)
# test_push_refuses_on_an_old_daemon_and_throttles_the_log    -> DaemonError("UnknownMethod", …) → reason "unsupported_daemon"; caplog has one WARNING per window
# test_push_refuses_on_a_put_refusal_with_its_code             -> AttachmentRefused("attachment_sha_mismatch") → reason "put_refused:attachment_sha_mismatch"
# test_push_refuses_on_transport_failure                       -> DaemonUnavailable → reason "transport"
# test_push_ledger_expires_and_caps
# test_pull_tries_hosts_in_order_and_verifies                  -> first host None, second returns tampered bytes (sha mismatch → skipped), third good → returned
# test_pull_returns_none_when_no_host_has_it
```

Write each with real assertions (the comment names the behaviour; the test body asserts it).

- [ ] **Step 2: Run to verify they fail** — Expected: `ModuleNotFoundError: server.sessions.attachment_transport`.

- [ ] **Step 3: Implement** the three files' changes. In `remote.py`, place the two methods beside `has_transcript` with a docstring sentence on why `session_id` is routing-only.

- [ ] **Step 4: Run** `server/tests/test_attachment_transport.py server/tests/test_remote_orchestrator.py` (adjust the second to whatever file covers `RemoteOrchestrator` method signatures) — Expected: PASS.

- [ ] **Step 5: Commit** — `feat(attachments): edge transport helpers — push with typed refusal, pull with verification`

---

### Task 4: Fleet wiring — push before send, create, and queue nudge; pull helper

**Files:**
- Modify: `server/sessions/fleet_orchestrator.py` (`send_prompt` becomes an explicit method; `_dispatch`; `drain_queue_once`; `_PER_SESSION` gains `attachment_put`, `attachment_bytes`; new `pull_attachment_bytes`)
- Test: `server/tests/test_fleet_attachments.py` (create; fake `_Router`/runner objects as in `server/tests/test_creds_broker_transport.py`)

**Interfaces:**
- Consumes: Task 3's `push_attachments`, `pull_attachment`, `PushLedger`, `AttachmentUnreachable`.
- Produces on `FleetOrchestrator`:
  - `self._push_ledger = PushLedger()` and `self._attachment_log = LogThrottle(window_s=300.0)` in `__init__`.
  - `async send_prompt(self, session_id, text, images=None, **kw)`: `ids = list(images or [])`; `host = await self._host_for(session_id)`; if `ids` and `host` and `host != self._primary`: `await push_attachments(self._orch_for_host_or_primary(host), host, ids, ledger=…, primary=self._primary, log_throttle=…)` (raises `AttachmentUnreachable`); then delegates to the existing per-session call (`self._make_per_session("send_prompt")(session_id, text, images, **kw)`). Remove `"send_prompt"` from `_PER_SESSION` so the explicit method is the one `__getattr__` no longer shadows (or keep it and have `__getattr__` prefer explicit methods — whichever the file's pattern already does; the test pins the behaviour).
  - `_dispatch`: before `create_session(**spawn_kwargs)` for a `host != self._primary`, if `kwargs.get("attachment_ids")`: `await push_attachments(self._router.get(host), host, ids, …)`; an `AttachmentUnreachable` here propagates (not swallowed by the `except Exception → try next host` arm — add an explicit `except AttachmentUnreachable: raise` before it).
  - `drain_queue_once`: before `maybe_start_queued()` on a host `!= self._primary`, `ids = await self._queued_attachment_ids()` (all attachment ids of rows with `status == "queued"` whose persisted params carry `attachment_ids` — read the same column `SessionOrchestrator._maybe_start_queued` reads, ~`orchestrator.py:6210`); push them to that host; on `AttachmentUnreachable` log the WARNING and `continue` (skip this host's nudge this tick).
  - `async pull_attachment_bytes(self, session_id: str | None, *, sha256: str, media_type: str) -> bytes | None`: candidates = the session's host (if any and `!= primary`) first, then every other reachable non-primary host from `self._router.names()`; `pull_attachment(candidates, sha256=…, media_type=…)`.
  - `forget_host` on the ledger when the fleet probe marks a host unreachable (hook where `_creds_unreachable` is updated, or document that TTL alone covers it if no such hook is reachable — say which in the commit body).

- [ ] **Step 1: Write the failing tests**

```python
# server/tests/test_fleet_attachments.py
# test_send_prompt_pushes_to_the_owning_worker_then_forwards        (runner records attachment_put before send_prompt; order asserted)
# test_send_prompt_to_the_primary_pushes_nothing
# test_send_prompt_pushes_to_the_sessions_current_host_after_a_move  (Review Focus 3: _host_cache says B; put recorded on B only)
# test_send_prompt_refuses_on_an_old_daemon_without_sending          (Review Focus 4: UnknownMethod → AttachmentUnreachable; send_prompt never called)
# test_create_session_pushes_before_the_daemon_create_on_a_worker
# test_create_session_attachment_failure_is_not_swallowed_by_host_cascade
# test_drain_queue_pushes_queued_attachments_before_the_nudge        (queued row with attachment_ids; put recorded before maybe_start_queued)
# test_drain_queue_skips_a_host_whose_push_failed
# test_pull_attachment_bytes_tries_session_host_then_others
```

- [ ] **Step 2: Run to verify they fail** — Expected: `AttributeError`/`TypeError` on the new methods.

- [ ] **Step 3: Implement** in `fleet_orchestrator.py`; extend the class docstring's RPC list with the two names.

- [ ] **Step 4: Run** `server/tests/test_fleet_attachments.py server/tests/test_fleet_orchestrator.py server/tests/test_creds_broker_transport.py server/tests/test_session_move.py` — Expected: PASS.

- [ ] **Step 5: Commit** — `feat(fleet): push attachments before send, create and queue nudge; host-addressed pull`

---

### Task 5: Surfacing the refusal — WebSocket bridge, HTTP route, web copy

**Files:**
- Modify: `server/bridge/ws.py` (~L2180 and the other `send_prompt` call sites that carry attachment ids: `except AttachmentUnreachable as exc: await _send(_prompt_rejected(msg, session_id, "ATTACHMENT_UNREACHABLE", message=str(exc))); return`)
- Modify: `server/api/sessions.py` (`send_session_prompt` and `create_session`: `except AttachmentUnreachable as exc → HTTPException(409, detail={"code": "attachment_unreachable", "message": str(exc), "reason": exc.reason})`)
- Modify: `web/src/features/sessions/sandboxCopy.ts` (or wherever `SESSION_MOVING`'s promptRejected copy lives — follow `web/src/ws/client.ts:953` to the reason→copy table): add `ATTACHMENT_UNREACHABLE: "An attachment could not reach the session's host — try sending again"`; if the frame's `message` is already rendered for unknown reasons, add only the table entry.
- Test: `server/tests/test_ws_prompt_refusals.py` (create, or extend the file that tests `promptRejected` for `SESSION_MOVING`), `server/tests/test_api.py` (append), the web unit test next to the copy table.

**Interfaces:**
- Consumes: `AttachmentUnreachable` (Task 3); `_prompt_rejected(msg, session_id, reason, **extra)` (`ws.py:2000`).
- Produces: WS frame `{"type": "promptRejected", "sessionId", "text", "attachmentIds", "reason": "ATTACHMENT_UNREACHABLE", "message": "..."}`; HTTP 409 body as above.

- [ ] **Step 1: Write the failing tests**

```python
# ws: a fake orchestrator whose send_prompt raises AttachmentUnreachable(reason="unsupported_daemon", attachment_id="a1", host="rocky", filename="shot.png")
#     → the socket receives one promptRejected frame with reason "ATTACHMENT_UNREACHABLE" and message containing "shot.png" and "rocky"; no WARNING with a stack trace (no auto-error); no "sent" receipt.
# http: POST /api/sessions/{id}/prompt → 409 {"detail": {"code": "attachment_unreachable", "reason": "unsupported_daemon", ...}}
# web: the copy table maps ATTACHMENT_UNREACHABLE to the exact string above
```

- [ ] **Step 2: Run to verify they fail** — Expected: the WS test sees the generic error path / the HTTP test gets 500.

- [ ] **Step 3: Implement** the three surfaces.

- [ ] **Step 4: Run** the server files plus `(cd web && npm run typecheck && npm run lint && npm run test)` — Expected: PASS (full `npm run test`, not a changed-files run).

- [ ] **Step 5: Commit** — `feat(prompts): refuse a prompt whose attachment could not reach its host, with a clear reason`

---

### Task 6: Pull on serve

**Files:**
- Modify: `server/api/attachments.py::serve_attachment`
- Test: `server/tests/test_attachments_api.py` (append)

**Interfaces:**
- Consumes: `FleetOrchestrator.pull_attachment_bytes(session_id, *, sha256, media_type)` (Task 4); `attachments.write_content`, `verify_blob`.
- Behaviour: when `storage_path` is missing: `sessions = getattr(request.app.state, "sessions", None)`; if it has `pull_attachment_bytes`: `data = await sessions.pull_attachment_bytes(row.session_id, sha256=row.sha256, media_type=row.media_type)`; `None` → the existing 404 `attachment file missing` (INFO `attachments.pull_failed id=%s reason=not_found`); bytes → `verify_blob` (an `AttachmentRefused` → 502 `{"code": "attachment_corrupt"}`), `write_content(data, row.media_type, sha256=row.sha256)` in a thread, then serve as today. Single-host (`sessions` lacks the method) → unchanged 404.

- [ ] **Step 1: Write the failing tests**

```python
# test_serve_pulls_a_missing_file_from_the_fleet_and_caches_it   (fake app.state.sessions with pull_attachment_bytes returning PNG; first GET 200 with PNG body; file now exists; second GET served without calling pull — call count 1)
# test_serve_404s_when_no_host_has_the_bytes                      (pull returns None → 404 "attachment file missing")
# test_serve_refuses_a_pulled_blob_whose_sha_does_not_match       (Review Focus 2: pull returns b"tampered" → 502 attachment_corrupt; nothing written)
# test_serve_single_host_is_unchanged                              (app.state.sessions without the method → 404 as before)
```

- [ ] **Step 2: Run to verify they fail** — Expected: 404 where 200/502 is expected.

- [ ] **Step 3: Implement.**

- [ ] **Step 4: Run** `server/tests/test_attachments_api.py server/tests/test_share_artifact.py` — Expected: PASS.

- [ ] **Step 5: Commit** — `feat(attachments): serve pulls a worker-held attachment once and caches it`

---

### Task 7: Sweep loop on every daemon and at edge startup

**Files:**
- Modify: `server/sessions/orchestrator.py` (`start()` ~L3898: `self._attachment_sweep_task = asyncio.create_task(self._attachment_sweep_loop(interval=3600.0), name="attachment-sweep-loop")`; `_attachment_sweep_loop` beside `_worktree_janitor_loop`; `stop()` cancels it with `cancel_and_reap` like the janitor)
- Modify: `server/app.py` (~L410: after `sweep_orphans`, `n2 = await _attachments.sweep_unreferenced_files(_db)`; log `startup: swept %d unreferenced attachment file(s)` when `n2`)
- Test: `server/tests/test_attachment_sweep_loop.py` (create)

**Interfaces:**
- Consumes: `attachments.sweep_unreferenced_files(db, older_than_seconds=86400)` (Task 1).
- Produces: `async _attachment_sweep_loop(self, interval: float) -> None` — no leading sleep (first pass at start), `async with db_session() as db: n = await sweep_unreferenced_files(db)`; INFO `attachments.sweep removed=%d dir=%s` when `n`; a raising pass logs WARNING with `exc_info` and the loop continues; cancellation propagates (never `except BaseException`).

- [ ] **Step 1: Write the failing tests**

```python
# test_sweep_loop_runs_a_pass_at_start_and_logs_removals   (monkeypatch sweep_unreferenced_files → returns 2; run one iteration via a short interval + cancel; caplog has "attachments.sweep removed=2")
# test_sweep_loop_survives_a_raising_pass                   (first call raises OSError, second returns 0; loop still alive after both; one WARNING)
# test_orchestrator_start_registers_and_stop_reaps_the_loop (task named "attachment-sweep-loop" exists after start(); gone after stop())
# test_edge_startup_sweeps_once                             (create_app TestClient lifespan calls sweep_unreferenced_files once — patch and count)
```

- [ ] **Step 2: Run to verify they fail** — Expected: `AttributeError: _attachment_sweep_loop`.

- [ ] **Step 3: Implement** (reuse `cancel_and_reap` from `server/aio.py` for teardown — the cancel rule).

- [ ] **Step 4: Run** `server/tests/test_attachment_sweep_loop.py server/tests/test_no_swallowed_outer_cancellation.py server/tests/test_worktree_janitor.py` — Expected: PASS.

- [ ] **Step 5: Commit** — `feat(attachments): hourly reference-aware sweep in every daemon, once at edge startup`

---

### Task 8: Docs

**Files:**
- Modify: `docs/runbooks/rocky-session-host.md` §4.0 (the precondition's attachments gate becomes "landed in PR #<this>"; add the log lines `attachments.pushed`, `attachments.push_failed`, `attachments.pulled`, `attachments.sweep removed=` to the log-lines list; one sentence that a worker's `attachments/` is a cache swept hourly)
- Modify: `docs/superpowers/specs/2026-12-08-attachments-over-rpc-design.md` status line → "implemented in PR #<this>"
- Modify: `docs/product/features/attachments.md` if it exists (grep `docs/product/features` for "attachment"); otherwise add a short "Cross-host transport" section to whichever feature doc covers pasted images/share_artifact (grep `share_artifact` under `docs/product/features/`).
- Test: `python scripts/brand_ratchet.py` (green; build any legacy prefix from constants), `server/tests/test_brand_ratchet.py`.

- [ ] **Step 1: Write the docs** per above.
- [ ] **Step 2: Run** the ratchet + `server/tests/test_brand_ratchet.py` — Expected: PASS.
- [ ] **Step 3: Commit** — `docs(attachments): cross-host transport, runbook gate and log lines`

---

### Task 9: Full gate and PR (controller)

- [ ] ruff, mypy, core suite, server suite `-n 4` (background, tee'd; grep the log for `failed`), web typecheck/lint/test/build.
- [ ] Branch `feat/attachments-over-rpc` off `origin/master`; PR body cites the spec and plan, says the cutover gate is now met on the code side, ends with `Refs #3336 (left-open: awaiting_deploy_or_condition — operator cutover per runbook §4.0 after deploy)` and the Claude Code trailer. Non-draft; `gh pr merge <#> --squash --auto`.
