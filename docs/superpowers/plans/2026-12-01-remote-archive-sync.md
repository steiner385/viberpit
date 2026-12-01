# Archive / delete sync between ViberPit and the Claude apps (2026-12-01)

**Ask (operator, 2026-12-01):** "if a session is archived or deleted on one end, it should be
archived/deleted on the other too" — ViberPit vs Claude Desktop (claude.ai Remote Control).

**Owner decision (2026-12-01):** a ViberPit-run session *deleted* in the Claude app is
**archived** in ViberPit (never permanently deleted — that would rmtree a worktree with possibly
unpushed work on one click elsewhere). Everything else mirrors exactly.

## Verified facts (Principle III — live API + CLI 2.1.333, 2026-12-01)

1. Each ViberPit CLI spawn opens a NEW claude.ai bridge session; the record's
   `remote_control_url` holds only the newest (`https://claude.ai/code/session_…`). It is NOT
   cleared when the CLI exits.
2. A CLI exiting cleanly archives its own bridge session ("deferred archive"): observed on a
   ViberPit archive → claude.ai `session_status=archived, connection_status=disconnected`
   within 4 s. A hard-killed CLI leaves it `idle`/`disconnected` forever (Desktop ghosts).
3. Archiving from another client (what Desktop does) while the CLI runs: claude.ai reports
   `archived` + **`connected`**, and the CLI keeps running (observed 30 s). `archived+connected`
   therefore means "archived elsewhere"; a self-archive at exit is `disconnected`.
4. Deleting from another client: `GET /v1/sessions/{id}` → **404**; the CLI keeps running.
5. Endpoints (headers as `client._headers`):
   * archive: `POST /v1/sessions/{session_…}/archive` body `{}` → 200, also 200 when already
     archived (CLI also treats 409 as "already archived").
   * delete: `DELETE /v1/code/sessions/cse_{id without "session_"}` body `{}` → 200
     (Desktop's call; the CLI maps `session_X` → `cse_X`).
   * get: `GET /v1/sessions/{session_…}` → 200 object, 404 when deleted.
   * No archived-by field exists on a session.

## Design

All of it runs in `RemoteSessionsService` (daemon, refresh authority only — the only place the
claude.ai logins may be used) and is gated by the existing `VIBERPIT_REMOTE_SESSIONS_ENABLED`
plus a new `VIBERPIT_REMOTE_ARCHIVE_SYNC_ENABLED` (default **true**; off = no inbound
archives, no reconcile archives, no delete-on-delete — the foreign-session buttons still work,
they are explicit person actions).

### A. Inbound: the Claude app archived/deleted a ViberPit-run session → archive it in ViberPit

* New injected provider `owned_live: () -> list[(vp_session_id, account, url)]` — records with a
  `remote_control_url` AND a live driver (`orchestrator._drivers.get(id) is not None`).
* After each account refresh, for each owned-live entry of that account, key =
  `listing.session_key(url)`:
  * found in `state.raw` with `session_status == "archived"` and `connection_status ==
    "connected"` → candidate `"archived"`;
  * key was seen in an earlier listing of this account and is now absent from `state.raw` →
    confirm with `client.get_session`; `UpstreamError(KIND_NOT_FOUND)` → candidate `"deleted"`
    (any other error: no action this round).
* Debounce: act only when the same `(vp_id, key, how)` is a candidate on **two consecutive
  refreshes** (rules out the ms window where a ViberPit-stopped CLI archives before its driver
  is unregistered).
* Action: injected async callback `archive_owned(vp_id, how, key)`; `service_for` wires it to
  `orchestrator.archive_session(vp_id, archived_by="claude-app", context={"reason": "archived
  in the Claude app" | "deleted in the Claude app", "remoteSessionId": key})`. Log INFO
  `remote sessions: <vp_id> was <how> in the Claude app; archived it here`. Each key acted on
  once per process.

### B. Outbound: ViberPit archived/deleted its session → archive/delete it on claude.ai

* **Archive (reconcile, covers hard-killed CLIs):** injected async provider `retired_urls() ->
  list[(account, url)]` reading DB rows with `status in INACTIVE_SESSION_STATUSES` and
  `remote_control_url` not null. On each **complete deep walk** of an account, any raw session
  of that account whose id is a retired key and whose `session_status != "archived"` →
  `client.archive_session`. Once per key per process (so an un-archive done afterwards in the
  Claude app sticks). A clean CLI exit already archives (fact 2); this catches ghosts.
* **Permanent delete:** `orchestrator.permanent_delete` reads the row's `account` +
  `remote_control_url` BEFORE deleting; after a successful delete it spawns (best-effort, never
  fails the delete) `service_for(self).retire_deleted(account, url)` → `client.delete_session`
  (404 = already gone = fine). No-op when the service is disabled/not authority.

### C. Sessions started in the Claude app (the Remote group): archive / delete from ViberPit

* `service.archive_remote(session_id)` / `service.delete_remote(session_id)`: resolve the
  account with `_account_of` (refusals as today), call the client, then drop/mark the id in that
  account's `state.raw` + `state.sessions` so the next list omits it at once, and retire any
  watcher (`_retire`).
* Plumb exactly like `remote_session_prompt`: daemon RPCs `remote_session_archive` /
  `remote_session_delete` (`server/ipc/remote_sessions_rpc.py`), facade
  (`server/sessions/facade.py`), `RemoteOrchestrator` (`server/sessions/remote.py`), any fleet
  delegation the prompt uses, routes `POST /api/remote-sessions/{id}/archive` and
  `DELETE /api/remote-sessions/{id}` — person-only (`_human_gate`) and audited
  (`remote_session.archive` / `remote_session.delete`, outcome included).
* Web: `useArchiveRemoteSession` / `useDeleteRemoteSession` in `web/src/api/remoteSessionsHooks.ts`
  (invalidate the remote-sessions list), and Archive + Delete actions on `RemoteSessionPage`
  (Delete behind a confirm dialog that says it deletes it in the Claude apps too); after either,
  navigate back to the list. Update `RemoteSessionPage.test.tsx` (it currently asserts no
  archive control) and add tests.

## Tasks (subagent-driven)

1. **Backend sync engine** — client `archive_session` / `delete_session` / `get_session`; A; B;
   the config flag (both `Settings` classes in `server/config.py`, documented next to
   `remote_sessions_enabled`); `service_for` wiring. Tests in `server/tests/test_remote_sessions.py`
   against `FakeApi` (extend it with archive/delete/get), plus a focused orchestrator test for the
   permanent-delete hook.
2. **Foreign archive/delete** — C, server + web.

Gates: `ruff check src/ server/`, `mypy server/ --ignore-missing-imports`, server tests touching
remote sessions + orchestrator archive/delete tests, `web/`: `npm run typecheck`, `npm run lint`,
full `npm run test`, `npm run build`.
