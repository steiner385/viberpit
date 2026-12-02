# Moving the ViberPit primary to another host

How to move the whole **primary role** from one host to another with one short, drained
outage. The primary is everything that must sit beside the canonical account store: the edge
(`viberpit.service`), the deploy controller, the health timer, the primary daemon (the sole
Claude credential authority), the Codex credential authority (`viberpit-codex-auth.service`),
Postgres (the `ccswitch` database), the account store `~/.claude-accounts`, the shared
`~/.claude`, `~/avd-golden`, and the fleet mTLS CA. They move together: reauth and the token
sweep need the store on local disk (`flock` does not cross SSHFS), so an edge-only move is
unsafe.

Design and reasoning: [`docs/superpowers/specs/2026-12-02-primary-migration-to-thready-design.md`](../superpowers/specs/2026-12-02-primary-migration-to-thready-design.md).
Related runbooks: [host cutover](viberpit-host-cutover.md) (the drain/snapshot/restore pattern
this copies), [onboarding a session runner](onboarding-a-session-runner.md),
[Codex credential authority](codex-credential-authority.md),
[Postgres cutover](postgres-cutover.md), [display bridge](display-bridge.md).

## Roles in this runbook

| Role | Meaning | 2026-12 migration |
|---|---|---|
| **old primary** | Runs the primary role today; becomes a worker | dobby, `100.102.11.121` |
| **new primary** | Takes the primary role | thready, `100.65.135.111` |
| **workers** | Other session runners; only their mount source and DB/authority addresses change | rocky, `100.69.70.109` (and the old primary, after the swap) |
| **display target** | The desktop that GUI windows from other hosts land on | dobby |
| **service name** | Host-independent tailnet name for the UI; follows the primary | `svc:viberpit` → `https://viberpit.tail0dd570.ts.net` |

Hostnames, paths and IPs in commands below are for this migration; substitute your own.

## Ground rules

- **One stage at a time, owner approval per stage.** Ask "Run stage N now?" before each; on no,
  stop. Only stage 3 stops sessions, and the owner is present for it.
- Tee every stage's output to `/tmp/primary-migration-<stage>.log`. Sanitized receipts (IDs,
  statuses, counts, SHAs; never prompts, tokens or env values) go to
  `~/.local/state/viberpit-cutover/` on the host they concern.
- Secrets move host-to-host as root, `0600`; never print, paste or commit them.
- **Never two credential authorities.** At no moment may both hosts mint Claude envelopes or both
  run `viberpit-codex-auth`. The new primary's Codex authority stays **masked** until stage 3
  step 6.
- Never force-stop a turn to meet the window: **drain cap 30 minutes → abort** and reschedule.
- Nothing is deleted on the old primary until the soak ends and the owner approves.

---

## Stage 1 — new primary → display target (no outage)

Only needed if the new primary should open GUI windows on another host's desktop.

- [ ] Settings → Fleet → `<new primary>` → Display = "`<display target>`'s desktop".
- [ ] Start a session on the new primary that runs `xeyes`. Expected: the window opens on the
  display target and the chip reads `→ dobby: bridge up`. A fallback reason → follow
  [display-bridge.md](display-bridge.md) § 5.
- Rollback: set Display back to "Local".

---

## Stage 2 — build the new primary's side (no outage)

Nothing in this stage serves traffic or mints credentials.

1. **Postgres 16 on the new primary.** Install `postgresql-16`. `listen_addresses` = the tailnet
   address only (no LAN listener). `pg_hba.conf`: `host ccswitch ccswitch <ip>/32 scram-sha-256`
   for the old primary, every worker and the new primary itself. Set `wal_level=logical` now, so
   stage 3 step 8 (reverse replication) needs no restart. Install the host-local priority
   drop-in (`/etc/systemd/system/postgresql@16-main.service.d/priority.conf`, see
   `deploy/README.md` § "Resource priority on a shared server"). Create role `ccswitch` and an
   empty database `ccswitch` with the old cluster's locale and encoding (resolve any collation
   version warning on the new cluster, do not copy it). Load the schema only:
   `pg_dump --schema-only -d ccswitch` on the old primary → `psql` on the new.
2. **Logical replication, old → new.** On the old primary set `wal_level=logical` (a Postgres
   restart: do it when nothing is mid-turn, it blips every daemon's DB pool) and run
   `CREATE PUBLICATION viberpit_move FOR ALL TABLES;` in `ccswitch`. On the new primary,
   `CREATE SUBSCRIPTION viberpit_move CONNECTION '…old primary…' PUBLICATION viberpit_move;`
   (the connecting role needs `REPLICATION` on the publisher). Expected: `pg_stat_subscription`
   streaming, the initial copy (66 GB here) completes, lag under 5 s at steady state.
   Logical replication does **not** carry sequences; stage 3 syncs them.
3. **Runtime.** The new primary's checkout at the currently deployed SHA, venv built, `web/dist`
   built. Install `viberpit.service`, `viberpit-deploy-controller.service`,
   `viberpit-health.timer` and the **local** `viberpit-daemon.service` template, all **not
   enabled**. The host's running worker daemon (remote template) keeps running. Install the repo's
   `deploy/*.service.d/priority.conf` drop-ins (see `deploy/README.md` § "Resource priority on a
   shared server") so CI runners cannot starve the edge.
4. **Env.** Build `/etc/viberpit/viberpit.env`, `daemon.env` and `daemon-endpoint.env` from the
   old primary's (copied root-to-root, `0600`; `daemon-endpoint.env` `0644`), changing only:
   - `VIBERPIT_DB_URL` → the new primary's local Postgres;
   - `VIBERPIT_PUBLIC_ORIGIN=https://viberpit.tail0dd570.ts.net` (the service name);
   - `VIBERPIT_SESSIOND_ENDPOINT=https://thready.tail0dd570.ts.net:9443` (in `daemon-endpoint.env`);
   - daemon role primary (omit `VIBERPIT_DAEMON_ROLE` or set `primary`).
   Keep the same `VIBERPIT_MASTER_KEY` and session secret, so tokens and cookies stay valid. Keep
   the dedicated-env drop-in pattern for the daemon (onboarding runbook § "Env collision").
5. **Codex authority, masked.** Per [codex-credential-authority.md](codex-credential-authority.md):
   the `ccswitch-auth` user, the pinned Codex binary, the real version/schema probe passing.
   Copy the live authority CA directory (`/root/ccswitch-codex-auth-ca-20260905`, root `0700`) and
   `/etc/viberpit/codex-auth.env`; mint a **server cert for the new primary's name** from the
   existing `server-ca` (a fresh CA is trusted by no runner); copy the `codex-edge` client
   identity for the new edge; mint `codex-runner:<old primary>` if the allowlist or files lack it.
   Install the unit, then `systemctl disable --now viberpit-codex-auth.service` and
   `systemctl mask viberpit-codex-auth.service`. Expected: `systemctl is-enabled
   viberpit-codex-auth.service` → `masked`.
6. **Fleet CA.** Copy `ca3.pem`, `ca3.key`, `ca3.srl`, `ca.pem` and `ca-bundle.pem` to the new
   primary's `/etc/viberpit/tls` (root, key `0600`). Mint its server cert for
   `thready.tail0dd570.ts.net` (if its worker cert does not already cover it) and an edge client
   cert (`CN=edge`) with [onboarding](onboarding-a-session-runner.md) Step 3 Option A; verify
   each with `openssl verify -x509_strict -CAfile …`. Copy `/mnt/hdd-storage/ccswitch-ca` to
   `/var/lib/viberpit/ca-backup` on the new primary (root `0700`).
7. **Mount drop-ins, staged not applied.** Write (do not install or reload) the stage 3 step 5
   drop-ins under `/root/primary-migration/dropins/<host>/` for every host.
8. **Pre-warm rsync** of `~/.claude-accounts`, `~/.claude`, `~/avd-golden` and
   `/var/lib/ccswitch-codex-auth` to staging copies under
   `/home/tony/.primary-migration-staging/` on the new primary
   (`rsync -aHAX --numeric-ids --delete`). Never onto live paths: on a worker those are still
   SSHFS mounts of the old primary.
9. **Service name + rehearsal.** Tailscale admin console: define `svc:viberpit`, tag the new
   primary, grant the owner. Start the new edge on `:8788` against an **empty scratch database
   `ccswitch_rehearsal`** — **never the subscriber `ccswitch`**: the edge writes at startup, and
   the replicated fleet rows would let it reach the live daemons. Run it with
   `VIBERPIT_ASSISTANT_ENABLED=false` and automations and the Backlog Runner off. Serve it with
   `tailscale serve --service=svc:viberpit --https=443 http://127.0.0.1:8788`. Expected from the
   owner's phone: the UI loads at `https://viberpit.tail0dd570.ts.net` and `GET /api/me` returns
   the owner's login. Then stop the edge, remove the service serve, `DROP DATABASE
   ccswitch_rehearsal`.

Rollback: `systemctl disable` everything installed, drop the subscription and the publication,
remove the staging copies. Nothing live changed.

---

## Stage 3 — the swap (the one outage, owner present)

1. **Pause.** Deploy controller; `viberpit-health.timer` on the old primary;
   `viberpit-daemon-ensure.timer` on every worker and on the new primary; Backlog Runner and
   automations (UI kill switches).
2. **Drain.** `begin_drain` on every daemon; poll `drain_status` until `ready` with zero busy and
   zero condensing sessions. **If not ready within 30 minutes: abort** — undo step 1, reschedule.
   Then `snapshot_deploy` on each daemon; keep the snapshots privately under
   `/root/primary-migration/` (log IDs and statuses only).
3. **Stop.** On the old primary: `viberpit`, `viberpit-deploy-controller`, `viberpit-codex-auth`,
   `viberpit-daemon`. Then every worker's daemon and the new primary's worker daemon. Then
   `viberpit-mounts` on every host that has it.
4. **Data, with every writer stopped.**
   - Postgres: wait for `pg_stat_subscription` lag 0, then
     `ALTER SUBSCRIPTION viberpit_move DISABLE;`.
   - **Sync every sequence before the first write.** On the old primary generate the statements:
     `SELECT format('SELECT setval(%L, %s, %s);', schemaname || '.' || sequencename,
     coalesce(last_value, 1), last_value IS NOT NULL) FROM pg_sequences;` and run the output on
     the new primary.
   - `DROP SUBSCRIPTION viberpit_move;`
   - Verify: row counts of `sessions`, `session_events` and `ci_test_result` match on both
     sides; on the new primary an insert + delete of one row in `sessions` succeeds (proves the
     sequences).
   - Files: final `rsync -aHAX --numeric-ids --delete` old → new **live** paths for
     `~/.claude-accounts`, `~/.claude`, `~/avd-golden` and `/var/lib/ccswitch-codex-auth` (same
     owner and mode). On the new primary, unmount its SSHFS mounts first so the live paths are
     local directories. Check `~/.claude/CLAUDE.md` is still the symlink into
     `~/.claude-accounts/shared/CLAUDE.md`, and the `~/.claude` git repo is intact.

   **GO / NO-GO (owner):** counts match, the probe passed, rsync exited 0. **NO-GO** → start the
   old primary's original units, re-enable the timers; done. Until the new primary takes its first
   write, the old primary's data is still authoritative.

5. **Roles and mounts** — install the staged drop-ins, `systemctl daemon-reload`:
   - **New primary:** daemon unit → the local template, role primary; remove
     `require-mounts.conf`. `viberpit-mounts` drop-in (archives stay on the old primary for now):
     `VIBERPIT_MOUNT_PATHS=/mnt/hdd-storage`,
     `VIBERPIT_MOUNT_SOURCE_HOST=tony@100.102.11.121`,
     `VIBERPIT_MOUNT_OPTIONAL_PATHS=/mnt/hdd-storage`. Optional means a down old primary
     degrades archiving instead of failing the unit; the primary daemon keeps no `Requires=` on it.
   - **Old primary:** daemon unit → the remote template, role worker, `VIBERPIT_DB_URL` → the new
     primary (keep its dedicated `daemon.env` drop-in). Install `viberpit-mounts` and
     `require-mounts.conf`; drop-in `VIBERPIT_MOUNT_SOURCE_HOST=tony@100.65.135.111`,
     `VIBERPIT_MOUNT_PATHS="/home/tony/.claude-accounts /home/tony/.claude /home/tony/avd-golden"`,
     `VIBERPIT_MOUNT_COHERENT_PATHS="/home/tony/.claude-accounts /home/tony/.claude"` (its desktop
     writes `~/.claude` through the mount, so it gets the coherent profile). **Move** its local
     `~/.claude-accounts`, `~/.claude` and `~/avd-golden` aside to `*.pre-thready-20261202` so the
     mountpoints are empty — **never delete them**.
   - **Workers:** drop-in `VIBERPIT_MOUNT_SOURCE_HOST=tony@100.65.135.111`,
     `VIBERPIT_MOUNT_PATH_SOURCES=/mnt/hdd-storage=tony@100.102.11.121`,
     `VIBERPIT_MOUNT_OPTIONAL_PATHS=/mnt/hdd-storage`; `VIBERPIT_DB_URL` → the new primary.
   - **Every host:** `VIBERPIT_CODEX_AUTHORITY_ENDPOINT` (runner env and edge env) → the new
     primary's authority (`https://thready.tail0dd570.ts.net:8442`).
6. **Start**, in order:
   1. New primary: `systemctl unmask viberpit-codex-auth.service` then `systemctl enable --now`
      it; then the daemon, the edge, the deploy controller.
   2. Old primary: mounts, then daemon. Workers: mounts, then daemon. New primary: the archive
      mount.
   3. Fleet registry: `PUT /api/fleet/hosts/<host>` for every changed endpoint, `sshHost` or
      `repoPath` (`PUT`, not `PATCH`).
   4. `restore_deploy` on each daemon; inspect every failed or replayed result; check
      `resume_recovery_status`. A lease denial can be correct if another host owns the session.
7. **Address.** Point `svc:viberpit` at the new primary's `:8787`. On the old primary,
   `tailscale serve :8443` → a static "moved to `https://viberpit.tail0dd570.ts.net`" page.
8. **Reverse replication for the soak.** On the new primary
   `CREATE PUBLICATION viberpit_back FOR ALL TABLES;` in `ccswitch`. On the old primary truncate
   its `ccswitch` tables (it is now the standby) and `CREATE SUBSCRIPTION viberpit_back …`. Add a
   root timer on the old primary that nightly rsyncs the new primary's store into the dated
   `*.pre-thready-…` copies.
9. **Resume.** Re-enable the timers, automations and the Backlog Runner.

Rollback after step 6: stop the new primary's primary services; let reverse replication catch the
old primary up, then sync its sequences the same way; undo the step 5 drop-ins; move the old
primary's `*.pre-thready-*` directories back; start its original units and re-mask the new
primary's Codex authority.

---

## Stage 4 — verify and soak (7 days)

Record each line in the Receipt below.

- [ ] Edge health, startup report and the expected SHA at the service name; the UI loads from a
  phone and from the display target's browser.
- [ ] One fresh Claude turn and one fresh Codex turn on each host.
- [ ] A reauth flow completes on the new primary.
- [ ] Runners receive a new credential-envelope generation from the new primary, and the old
  primary mints none (`journalctl` on it shows no envelope mint after the swap).
- [ ] Display-needing sessions on the new primary and on each worker open on the display target.
- [ ] `scripts/viberpit-health-check.sh` § 6 torn-read counters are 0 on every worker for 4 h. If a
  worker's counter is non-zero (the display target's desktop now rewrites files under
  `~/.claude`), add `/home/tony/.claude` to that worker's `VIBERPIT_MOUNT_COHERENT_PATHS` and
  remount when idle (`deploy/README.md` § "Cache profiles").
- [ ] A deploy through the controller on the new primary reaches every host.
- [ ] Edge p95 for `GET /api/sessions` under CI load < 500 ms; if not, raise the `priority.conf`
  weights before the soak ends.
- [ ] Clients re-pointed by the owner: the Android app (Server picker), PWA, bookmarks; push
  re-registered; each MCP one-tap connector signed in again.
- [ ] The old primary's ViberPit RSS/CPU, before vs after.

---

## Stage 5 — clean-up on the old primary (after the soak, owner approval)

- [ ] Drop the reverse subscription and publication. `pg_dump -Fc ccswitch` on the old primary to
  `/mnt/hdd-storage/session-backups/ccswitch-pre-thready-<date>.dump`; owner approves → `DROP
  DATABASE ccswitch` there. Its Postgres server stays if it hosts other databases.
- [ ] Disable and remove the old primary's edge, deploy controller, health timer and Codex
  authority units, the nightly rsync timer and its `tailscale serve :8443`. Delete the dated
  `*.pre-thready-*` copies only with owner approval.
- [ ] Repo PR: flip the default mount source in `deploy/bin-viberpit-mounts.sh` to the new primary
  and update the `deploy/viberpit-mounts.service` comments.
- [ ] Revisit `/etc/watchdog.conf` load thresholds on the old primary and install suitable ones on
  the new primary (`deploy/README.md` § "Hardware watchdog load thresholds").
- [ ] Update notes and memories that name the old primary as the edge.
- [ ] Archives (`/mnt/hdd-storage/ccswitch-archives`) stay on the old primary until the owner
  decides where they live.

---

## Receipt

