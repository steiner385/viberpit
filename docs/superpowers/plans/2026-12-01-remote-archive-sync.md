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
* A key counts as "seen" (so its later absence can mean deleted) only after a row re-read in
  that refresh shows it `connected` and not archived — proof it is the live CLI's own bridge.
  A record's url can be stale (a new CLI whose enable failed keeps the old one), and deleting
  that old ghost in the Claude app must not archive the running session (review finding).
* Debounce: act only when the same `(vp_id, key, how)` is sighted on consecutive refreshes
  spanning at least `ARCHIVE_CONFIRM_S` (30 s), each sighting from a row re-read by that
  refresh (a shallow poll's replayed tail is no sighting). Forced reads can come seconds apart
  and a stopping CLI's bridge is `archived`+`connected` for a few seconds. A failed archive
  here is retried on the next refresh.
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

## Known limitations

* Only a record's newest bridge session is known; older ones from earlier spawns were archived
  by their own CLIs at exit, and a permanent delete does not delete those.
* The archived-session cap purge runs inside each daemon; on a worker host it does not delete
  the (already archived) claude.ai session.

## Addendum (2026-12-01, owner: "build it now") — worker hosts (rocky, thready)

The first cut synced only the primary's own sessions: the claude.ai logins live only on the
primary (constitution II), the primary daemon has no client to other daemons (only the edge's
`FleetOrchestrator` routes by host), and a permanent delete runs on the owning host.

**Detect on the primary, act on the edge** — the `archive_reopen_loop` pattern (#3142):

* Service `sync_owned(owned, failed) -> {"archive": [{"vpId", "how", "key"}]}` (daemon RPC
  `remote_sessions_sync`). The edge pushes the FLEET-WIDE list of live ViberPit sessions with a
  Remote Control url (`[vp_id, account, url]`, status not in `INACTIVE_SESSION_STATUSES`) and
  the keys whose archive failed last round; it gets back (and the service clears) the confirmed
  inbound archives.
* While an edge snapshot is fresh (`EDGE_OWNED_TTL_S`), it is the inbound source of live owned
  sessions and confirmed decisions are QUEUED for the edge instead of archived locally.
  Liveness no longer needs a local driver: the evidence rules (fresh `connected` sighting,
  30 s confirmation) already prove a CLI is attached. Without a fresh snapshot (single-process
  dev, an edge without the loop) the service falls back to today's local-driver path.
* Reconcile's "never touch a live key" guard also covers the snapshot's keys.
* Edge `FleetOrchestrator.remote_archive_sync_loop()` (every `POLL_S`): fleet `list_sessions` →
  `remote_sessions_sync` on the primary → `self.archive_session(vp_id, archived_by="claude-app",
  context=…)` routed to the owning host; failures go back as `failed` next round.
* Permanent delete: `FleetOrchestrator.permanent_delete` reads the row (`host`, `account_name`,
  `remote_control_url`) first; after the owner deleted it and the owner is NOT the primary (the
  primary's own hook already retires it), it calls the primary's new `remote_session_retire`
  RPC (`retire_deleted`). Best effort; never fails the delete.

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
