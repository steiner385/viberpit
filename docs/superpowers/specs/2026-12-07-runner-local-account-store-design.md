# Runner-local account store: rocky stops mounting `~/.claude-accounts`

**Status:** design, 2026-12-07, **approved by the owner 2026-12-07**. Closes the last open item of the
credential broker (`2026-10-02-claude-credential-broker-design.md` §4 "Decommissioning the
mount") and the parked half of #3336. Owner decisions: ledger ownership A, the
`creds_sync` transport, attachments over RPC (§6a) and host scope with the store sentinel (§6b)
(*Approaches*). Everything under
*Decisions* is the designer's call for the owner to check.

## Intent

The remote session host (rocky, `VIBERPIT_DAEMON_ROLE=worker`) still mounts the primary's
`~/.claude-accounts` over sshfs. The broker moved Claude tokens, the MCP view and Remote
Control tokens onto the `creds_sync` push, but everything else a worker needs is still read,
and in the ledger's case *written*, through that mount: the account manifest, the ledger, the
root `config.json`, the captured per-account `.claude.json` files and the shared overlay, the
MCP client registry, and the per-account `CLAUDE_CONFIG_DIR` every session launches with.

Why finish it: the mount is the last place account state crosses hosts. `flock` does not
exclude across sshfs (verified 2026-08-22), so every worker ledger write is a potential lost
update against the primary; a stalled mount parks the daemon's event loop (#2852); and the
600 s attribute cache has produced torn reads of files rewritten underneath it (#1005). When
the mount is gone, the primary is the only writer of the store, a worker holds no account
secret beyond leased envelopes, and the mount-level bug class cannot recur.

What stays mounted: `~/.claude` (skills, hooks, plugins, **and `projects/`, where every
Claude transcript actually lives**: each account dir's `projects`, `file-history` and
`CLAUDE.md` entries are symlinks into it) and the optional `/mnt/hdd-storage` archive mount.
Moving `~/.claude` is a separate follow-up, as the broker spec said.

## Goals

1. Rocky runs sessions with `~/.claude-accounts` a plain local directory at the same path.
2. The primary is the only writer of `accounts.json`, `ledger.json`, `config.json` and the
   `store/` tree. A worker's legitimate state changes (usage it measured, status it observed,
   reservations it took) reach the primary's ledger within one push tick.
3. Session continuity, move (D-17) and dead-host adoption (spec 002) keep working: they read
   transcripts through `~/.claude/projects`, which does not change.
4. The cutover is a documented operator procedure with a verification checklist and a
   rollback (remount), and the runbook's remount recipe for the account store goes away.

## Non-goals

- Moving `~/.claude` off sshfs (#3246 tracks its cache problem separately).
- Cross-host transcript replication. Transcripts stay on the shared `~/.claude` mount.
- Copilot on workers. The fleet has no registered Copilot account; `store/copilot/` tokens
  are not pushed. A Copilot account launched on a worker fails closed (no token dir).
- A worker fetching Anthropic usage itself (see Decisions).
- A shared cross-host lock for the ledger. With one writer there is nothing to lock across.

## Anti-goals

- A second writer of any store file. If a worker ever writes `store/` or `accounts.json`
  the design has failed, whatever the test suite says.
- A refresh token, slot, setup token (`store/oat/`) or Copilot token on a worker's disk.
- Silently stale account state: a worker whose view lease has lapsed must *know* and *say*
  so — a throttled WARNING (`runner store view stale age_s=…; launches continue from the
  cached manifest`, once per 5 min) — but it does **not** refuse launches on the view lease:
  an edge that is alive but withholding the view (secret scan hit, unreadable store) must not
  become a launch outage, and a worker that lost the edge already fails closed for new
  launches through the envelope lease, exactly as today. (Amended 2026-12-07, final review.)

## Constraints

- Constitution II (one credential authority, per-process isolation), III (verify against the
  real binary and the live fleet), IV (security-first), V (TDD), VI (no parallel
  implementations: the view rides the existing push, caches live beside the existing caches).
- Workers have no client identity toward the primary (broker §2). Everything flows edge →
  worker in the push and worker → edge in its reply.
- `paths.root()` stays `~/.claude-accounts` (`VIBERPIT_HOME` override unchanged), so nothing
  that prints, compares or persists a config-dir path changes.
- All account-store IO on the worker stays off the event loop (`account_store_io`, #2852);
  the local filesystem is fast, but the wrapper is also the seam the tests pin.
- The `kindash` orphan dir on the primary (no manifest entry, stale since Oct 5) must not be
  reproduced on the worker: the view is driven by the manifest, never by `cfg/` listing.

## Approaches considered

### Ledger ownership (owner decision: **A**)

- **A. Primary owns it; worker writes ride back in the push ack.** The edge pushes a ledger
  snapshot; the worker applies its own writes to a host-local copy and returns them as deltas
  the edge applies on the primary under the ordinary ledger lock. Mirrors `mcp_offers`.
  Trade-off: a reservation taken on one host is invisible to the other for up to one tick
  (≤30 s), so two hosts can briefly pick the same account for rotation.
- B. Edge makes every account decision; worker never touches a ledger. Cleanest authority
  story, biggest refactor: rotation, picking and the poller all assume a local ledger.
- C. Each host keeps its own ledger; the edge merges for display. Smallest change, but
  reservations stop being fleet-wide and the Accounts page reconciles two histories.

### Transport (owner decision: **extend `creds_sync`**)

- **Extend `creds_sync`.** One RPC, one 30 s cadence, one lease, one reachability debounce.
  The worker returns a digest of the view it holds; the edge sends the full view only when
  the digest differs. Ledger deltas travel in the same ack.
- A separate `store_sync` RPC: cleaner boundary, but a second lease, cache and debounce.
- Worker pulls from the primary: ruled out by broker §2.

### Attachments (owner decision: **RPC bytes**)

- **Carry bytes over the daemon RPC** (§6a). Completes the no-mount goal; two RPC additions.
- Keep a narrow sshfs mount of `attachments/` only: zero code, write-once content-addressed
  files are immune to torn reads, but a FUSE mount stays under the account root and can stall
  attachment IO.
- Accept the regression until a follow-up: rocky sessions cannot see pasted images and their
  artifacts are not servable. Rejected as a default: visible breakage.

### Hosts in scope (owner decision: **rocky first, dobby after a soak, code
host-agnostic with the store sentinel of §6b**)

## Design

### 1. The view (edge → worker)

`FleetOrchestrator.push_credentials` adds one field group, built once per tick on the
primary and sent to each worker only when its last ack's `store_digest` differs from the
digest of what the edge would send:

```
store_view: {
  digest:        "<sha256 of the canonical JSON below>",
  manifest:      <accounts.json as read by account_registry.load_manifest, verbatim>,
  config:        <config.json as read by viberpit.config.load_config, verbatim>,
  ledger:        <ledger.json "accounts" map, every field (it holds no secrets)>,
  claude_json:   {<account>: <store/<account>.claude.json>},   # captured per-account state
  claude_shared: <store/claude.shared.json or {}>,
  mcp_clients:   <store/mcp.clients.json>,                      # ViberPit's own OAuth clients
}
```

- Only accounts in the manifest appear in `claude_json` (the orphan rule above).
- Secret scan before send: `assert_no_secrets` (account_registry, key-marker based) runs over
  `manifest`, `config`, `ledger` and `mcp_clients`. The captured `.claude.json` files trip a
  key scan on harmless keys (`claudeCodeFirstTokenDate`, `maxTokens`, …), so `claude_json`
  and `claude_shared` get a **value** scan instead: any string value matching an Anthropic
  key/token prefix (`sk-ant-`), a `Bearer ` header or a JWT shape fails the scan. A failure
  drops the field group for the tick with a WARNING naming the key path (never the value),
  and never costs the envelope lease. Files ship verbatim otherwise: `compose_claude_json`
  must see what the primary captured.
- A store that cannot be read costs the tick the view only (same stance as the MCP view).
- Size: the captured `.claude.json` files dominate (tens of KB each). Digest gating means
  the steady-state tick carries no view at all; a changed view is sent once.

### 2. The worker's local root

- `StoreViewStore` (`src/viberpit/store_view.py`, beside `mcp_view_store.py`): holds the
  last view in memory and in `$XDG_STATE_HOME/viberpit/state/claude-creds/store-view.json`
  (`0600`). It is **leased with the envelopes**: the edge sends its current view digest as
  `store_digest` on **every** push tick (the full `store_view` only when the digest changed),
  and the worker renews `synced_at` (`StoreViewStore.renew`) when that digest equals the one
  it holds; `is_stale()` once `lease_s` has passed without a sync or renewal. A lapsed lease
  is a throttled WARNING from the `creds_sync` handler (`runner store view stale age_s=…;
  launches continue from the cached manifest`, once per 5 min) and does **not** refuse
  launches — see the anti-goal. (Amended 2026-12-07, final review: the first cut renewed only
  on a changed view, so an unchanged store read as stale ~120 s after every change, and
  nothing read `is_stale()`.)
- `materialize()` runs **only when `root()` is provably host-local**
  (`server.ipc.runner_mcp.materialize_store_view`, the same fail-closed
  `server.obs.logdir.is_shared_dir` test `owns_account_dirs` uses), from both the
  `creds_sync` handler and the daemon boot. A worker that still mounts the primary's store
  (every worker before its cutover, and after a rollback) caches the view and logs
  `runner store view cached; root is shared, not materializing` (INFO, once per digest);
  materializing there would rewrite the primary's `accounts.json`/`ledger.json`, delete its
  captures and plant `.runner-view` on it. As a second line, `fleet_role.is_worker()` ignores
  a sentinel whose `primary` is this host's own name (ERROR once).
- `materialize()` is serialized: a process-wide lock around the whole call, unique
  (`mkstemp`) temp names, and `ledger.json` replaced under the ledger flock
  (`ledger.replace_accounts_locked`, never journaled; lock order ledger → journal) so a
  concurrent `locked_ledger` holder can neither write back a pre-view ledger nor be hidden.
  The boot materialize runs in the daemon lifespan **before** it yields, so before the socket
  binds and the first `creds_sync` can run its own.
- `materialize()` writes the view into the local `root()` the way the edge's own files look:
  `accounts.json`, `config.json`, `ledger.json`, `store/<account>.claude.json`,
  `store/claude.shared.json`, `store/mcp.clients.json`. Atomic temp+rename, `0600`, only the
  files whose bytes changed. Nothing else under `store/` is ever created on a worker (no
  slots, no `oat/`, no `copilot/`), so `discover_filesystem_accounts` finds nothing there and
  the manifest alone defines the account set.
- Why materialize rather than teach every reader about the view: `load_manifest`,
  `load_config`, `read_ledger`, `compose_claude_json`, `overlay_shared_claude_json` and
  `read_mcp_clients` are many call sites with one source of truth, the files. Writing the
  same files locally keeps one implementation of each reader (constitution VI). The two
  readers that already know about pushes (`read_shared_mcp`, `pushed_drop_keys`) keep
  answering from the MCP view.
- `runner_mcp.owns_account_dirs` opens by itself once `cfg_root()` is local, so the pushed
  MCP view is published into the local account dirs and terminal logins are offered back as
  today. `sync_local_dirs` additionally clears each dir's `mcp-needs-auth-cache.json` for
  servers whose bundle arrived or whose key is in `mcp_drop` (the edge's
  `clear_needs_auth_cache` only walks its own tree; this is the gap found in review).

### 3. Ledger writes on the worker (the delta journal)

Call sites keep using `locked_ledger()` unchanged. On a worker:

- `locked_ledger()` operates on the **local** `ledger.json`, flocked as today (two daemon
  threads on one host).
- Before yielding it snapshots the `accounts` map; after the body it diffs per account, per
  top-level field, and appends `{seq, ts, account, field, value}` records for every changed
  field in the **worker-writable set** to `LedgerJournal`
  (`$XDG_STATE_HOME/viberpit/state/claude-creds/ledger-journal.json`, `0600`, append-only
  until acked). Changes to any other field are logged at WARNING with the field name and
  **not** journaled: the worker has no business setting them.
- Worker-writable fields: `status` (only the values a worker may observe, spelled as the
  ledger spells them today: `ok`, `needs-reauth`, `org-denied`), `reservationUntil`, the
  `usage` blob `record_usage` writes (ordered by its inner `fetched_at`), the fetch-failure
  backoff fields `note_usage_fetch_failure` writes, and the process-quota snapshot fields
  `persist_quota_snapshot` writes. `slotRefreshRejected` is written only by the refresh
  authority and is edge-only. The exact list is a constant next to the ledger primitives so
  the writer and the edge's applier cannot drift.
- A `status` record for `needs-reauth` or `org-denied` also carries the **envelope
  generation and kind** the worker was holding when it saw the failure (the orchestrator
  knows both from the launch env), so the edge can tell a stale envelope from a revoked one
  (§4).
- Edge-only fields (`enabled`, `nickname`, `weeklyReservePct`, `allowExtraUsage`, account
  defaults) are never journaled. Their setters are only called from edge APIs today;
  `locked_manifest`'s `ManifestNotWritable` pattern is reused: a worker calling one of them
  raises `LedgerFieldNotWritable`, and the two edge-side callers that could be reached from
  a daemon (`_mark_needs_reauth`, `_mark_org_denied`) only touch `status`.
- The ack carries `ledger_deltas: [records…]` and the edge replies in the **next** push
  with `ledger_acked_seq: <n>`; the journal drops records `≤ n`. A daemon restart replays
  the persisted journal into the next ack, so a measured usage sample is never lost to a
  restart (the #2629 cache-survives-restart rule).
- Applying a snapshot on the worker: the pushed `ledger` replaces the local accounts map,
  then every **unacked** journal record is replayed on top, so a worker never sees its own
  write disappear and reappear.

### 4. Applying deltas on the primary

`FleetOrchestrator.push_credentials` hands each worker's `ledger_deltas` to
`ledger.apply_runner_deltas(led, records, host)` inside the primary's `locked_ledger()`:

| field | rule |
|---|---|
| `reservationUntil` | `max(local, delta)` — a reservation is never shortened by a late record |
| usage fields | newer `usageRecordedAt` wins; equal timestamps keep local |
| `status` | last-writer by record `ts`, and only to a worker-allowed value; `needs-reauth` / `org-denied` are applied **only if the record's envelope generation is the authority's current generation for that account** — a 401 against a generation the authority has already rotated past is a stale envelope, not a revocation, and is dropped (INFO). Setup-token envelopes never rotate, so a 401 on one is always current and lands at once |
| backoff fields | newer `ts` wins |
| process-quota fields | newer snapshot timestamp wins |
| anything else | ignored, counted, one WARNING per host per tick |

Records out of order or already applied (`seq ≤ last acked for that host`) are skipped.
The highest applied `seq` per host is persisted on the edge (beside
`envelope-generations.json`) and returned as `ledger_acked_seq`.

### 5. Launching sessions on a worker

Unchanged in shape: `compose(account)` returns `cfg_root()/<account>`, now a real local dir.
`reconcile_links` creates the `~/.claude` symlinks (`projects`, `file-history`, `CLAUDE.md`,
skills, plugins, settings) on first compose, so transcripts land on the shared mount exactly
as before and every transcript-path lookup on either host resolves. `compose` writes
`.credentials.json` with `mcpOAuth` from the pushed MCP view and no `claudeAiOauth` (envelope
held), and `.claude.json` from the materialized captured file plus the shared overlay.

`oauth_launch_env` on a worker uses the envelope or refuses to launch. The `store/oat/`
fallback is removed on workers (it would read a path that no longer exists; failing with a
clear "no envelope held" is better than `FileNotFoundError`).

### 6. Usage on a worker

A worker **stops fetching Anthropic usage**. `usage_for` on a worker returns
`last_recorded_usage` from the materialized ledger **with no cache TTL** (the primary's
sample is routinely 60–120 s old by the time the view lands, so `cached_usage`'s 60 s TTL
would answer `None` every tick). The primary's poller keeps the sample fresh and the view
carries every change. Reasons: the worker branch read the mounted slot for an access token
(`accounts.py:597`), which no longer exists; a setup-token envelope is not an OAuth access
token for the usage endpoint; and two pollers of one account were only ever tolerated, not
wanted. Because a worker never fetches, its `UsagePoller` records no consecutive failures,
so `_account_is_dead` cannot fire from staleness on a worker; "this account is dead" reaches
a worker only as the primary's `status` field in the view, and the worker's rotation monitor
acts on that. The process-backed quota refresher (#1442) keeps running on the worker
because the sessions whose processes report quota live there; its writes are journaled.

### 6a. The other root-relative directories

Review found three more things under `root()` that cross hosts through the mount today:

- **`archive/`** is already a symlink to `/mnt/hdd-storage/ccswitch-archives` on the primary
  and `VIBERPIT_ARCHIVE_HOME` names the same path. Unaffected; the cutover recreates the
  symlink in the local root (or sets `VIBERPIT_ARCHIVE_HOME` in the worker's daemon env).
- **`snapshots/`** (library snapshots before a mutation) is written and read only by edge
  routes. Unaffected; a worker never touches it.
- **`attachments/`** is a real cross-host dependency: the edge's upload route writes a
  pasted image there, the worker's `resolve_and_bind` hands the CLI a path under *its*
  `attachments_dir()`, and the worker's `share_artifact` ingest writes bytes there for the
  edge to serve. **Decided 2026-12-07 (see Approaches › Attachments):**
  carry the bytes over the daemon RPC. Edge → worker: the `send` RPC that binds attachment
  ids to a turn includes `{sha256, media_type, bytes_b64}` for every id whose
  content-addressed file the worker reported missing in its last `creds_sync` ack (or,
  simpler and chosen as the default: the daemon's `send` handler answers `missing: [ids]`
  and the edge re-sends once with bytes; the files are small images). The worker lands them
  with `write_content`, so the path the CLI gets is local. Worker → edge: a new
  `attachment_bytes(sha256, media_type)` RPC lets the edge pull an artifact the worker
  ingested when `/api/attachments/{id}` finds no local file; the edge then writes it with
  `write_content` so the pull happens once. Neither direction touches the account store.

### 6b. Scope across hosts: dobby, and non-daemon processes

Since 2026-12-03 dobby is also a worker and also mounts `~/.claude-accounts` from thready
(`docs/runbooks/primary-host-migration.md`). Goal 2 is not met until dobby is cut over too.
Dobby also runs the operator's desktop: the `viberpit`/`ccrun`/`ccmax` CLIs and hand-run
`claude` processes, none of which carry `VIBERPIT_DAEMON_ROLE`. On a cut-over host such a
process would act as the primary: `locked_manifest` would write `accounts.json`,
`is_refresh_authority()` would look for a slot that is not there, and `locked_ledger` would
write the local ledger unjournaled, to be overwritten by the next materialize.

**Decided 2026-12-07:** make "this store is a pushed materialization" a
host-level fact, not a process-env fact. `materialize()` writes a sentinel
`root()/.runner-view` (`{"primary": "<host>", "materialized_at": …}`); `fleet_role.is_worker()`
returns True when either the env var says so **or** the sentinel exists, so every role gate in
`ledger.py`, `account_registry.py` and `accounts.py` closes for CLI processes on a cut-over host
too. The CLI reports "this host is a runner; account changes are made on <primary>" instead of
writing. Code is host-agnostic; the cutover procedure (§7) runs on rocky first and, after a
soak the owner is happy with, on dobby.

### 7. Cutover (operator procedure, goes in the rocky runbook §4.0 and replaces the
account-store remount recipe)

Precondition: the daemon on rocky runs code with this design, has received at least one
view (`store-view.json` present under the state dir, daemon journal `runner store view
cached; root is shared, not materializing` — it never materializes while the store is
mounted), and the
Sessions page shows **no live session on rocky** (every live session's `CLAUDE_CONFIG_DIR`
is on the mount).

1. `systemctl stop viberpit-daemon.service` on rocky (drains; nothing to drain by precondition).
2. Edit `viberpit-mounts.service.d/source.conf`: `VIBERPIT_MOUNT_PATHS` lists every default
   path **except** `/home/tony/.claude-accounts`; `VIBERPIT_MOUNT_COHERENT_PATHS=` (empty).
3. `fusermount -u ~/.claude-accounts`; `mkdir -m 0700 ~/.claude-accounts` if the mountpoint
   dir vanished with the mount; `findmnt -T ~/.claude-accounts` must show the root fs.
4. `systemctl start viberpit-daemon.service`. This first start after the unmount is the first
   time the root is local, so boot materializes the cached view at once (the cache survives
   the restart), before the socket binds: `accounts.json`, `config.json`, `ledger.json` and
   `store/` exist before the first RPC.
5. Verify: `ls ~/.claude-accounts/store` shows only `*.claude.json`, `claude.shared.json`,
   `mcp.clients.json`; `ls ~/.claude-accounts/cfg/<acct>/` after one launch shows
   `.credentials.json` with `mcpOAuth` and the `projects` symlink into `~/.claude`; a
   session started on rocky connects to an OAuth MCP server (Settings › MCP Connected);
   its usage sample reaches the primary's ledger within 30 s (`ledger_deltas applied host=rocky`
   in the edge log); the Accounts page shows the same usage on both hosts.
6. Rollback: restore `source.conf`, `systemctl restart viberpit-mounts.service`, start the
   daemon. The local files are hidden under the mount, nothing to clean; the remount makes
   `root()` shared again, so the worker goes back to caching only and never writes the
   primary's files.

The daemon's `require-mounts.conf` drop-in keeps `Requires=viberpit-mounts.service` (the
`~/.claude` mount is still a hard dependency); only the path list changes, on the host, in
the drop-in that already names the host's source.

### 8. Observability

- Edge: `fleet.creds_sync host=… store view sent digest=…` (only when sent),
  `ledger_deltas applied host=… n=… skipped=…`, `store view unreadable; pushing envelopes
  only` (WARNING).
- Worker: `runner store view materialized files=…`, `ledger journal appended n=…`,
  `runner store view cached; root is shared, not materializing` (INFO, once per digest),
  `ledger journal field refused field=…` (WARNING), `runner store view stale age_s=…;
  launches continue from the cached manifest` (WARNING, once per 5 min).
- The fleet page's per-host row gains "store view: <age>" beside the existing creds age.

## Decisions (mine, for the owner to check)

- Same path, local dir, rather than a new root under `/var/lib`: zero path churn; the
  "owns account dirs" gate opens by itself.
- Materialize the view into the real files rather than teach every reader about a view
  object: one implementation per reader.
- Field-level diff journal rather than an operation log: call sites are untouched, the
  writable set is one constant.
- `needs_reauth` from a worker requires corroboration from the primary's slot.
- Workers stop polling Anthropic usage; the view carries the primary's numbers.
- `store/oat/` fallback removed on workers.
- Copilot stays out of scope (no registered Copilot account).

## Left to the builder

- Exact digest canonicalization (sorted keys, no whitespace) and where the per-host
  `ledger_acked_seq` lives on the edge.
- Whether `compose` on a worker should skip `claude.shared.json` when the view never
  arrived, or refuse to launch. (Resolved: the view lease only warns once stale; launches
  fail closed through the envelope lease.)
- Test fixtures: a two-root fixture (primary root + worker root) driving `creds_sync`
  end-to-end through `FleetOrchestrator.push_credentials` with a fake router, plus
  mutation tests for every row of the apply table.
- Updating `server/tests/test_mounts_unit.py` for the host-configurable path list and the
  runbook/`deploy/README.md` text.

## Verification against the live fleet (constitution III)

Before the cutover PR is called done: run the new daemon on rocky with the mount still in
place and confirm the view materializes nowhere (owns-account-dirs closed, files on the
mount untouched); then the operator cutover above, on a quiet rocky, with the checklist in
§7 as the acceptance list.
