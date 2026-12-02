# Moving the ViberPit primary to another host

How to move the whole **primary role** from one host to another with one short, drained
outage. The primary is everything that must sit beside the canonical account store: the edge
(`viberpit.service`), the deploy controller, the health timer, the primary daemon (the sole
Claude credential authority), the Codex credential authority (`viberpit-codex-auth.service`),
Postgres (the ViberPit database, `$PGDB` below), the account store `~/.claude-accounts`, the shared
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

## Legacy names used below

Several identities keep their pre-rename names (deliberately not renamed, see
`.brand-ratchet.toml` entry `not-renamed`). This runbook names them through shell variables, each
derived from the live system rather than retyped.

**Capture them once, in stage 2 before step 5, on the old primary**, while its Codex authority
unit is live and not held. A masked or uninstalled unit reports empty `User=`/`StateDirectory=`,
and an empty `AUTH_STATE` would turn the later `rsync --delete` into a mirror of all of `/var/lib`. Never
re-derive them later. As root:

```bash
install -d -m 0700 /root/primary-migration
PGDB=$(sed -n 's|^VIBERPIT_DB_URL=.*/||p' /etc/viberpit/viberpit.env)   # Postgres db; the role has the same name
AUTH_USER=$(systemctl show -p User --value viberpit-codex-auth.service)  # Codex authority Unix user
AUTH_STATE=/var/lib/$(systemctl show -p StateDirectory --value viberpit-codex-auth.service)  # its 0700 state dir
printf 'PGDB=%q\nAUTH_USER=%q\nAUTH_STATE=%q\n' "$PGDB" "$AUTH_USER" "$AUTH_STATE" \
  > /root/primary-migration/legacy-names.env
chmod 0600 /root/primary-migration/legacy-names.env
```

Copy that file root-to-root to the same path on the new primary. **Every later block that uses one
of these names starts with this load-and-guard** (as root, on whichever host runs the block); run it
first on the old primary right after capture. Proceed only when it prints `names OK`:

```bash
source /root/primary-migration/legacy-names.env
: "${PGDB:?}" "${AUTH_USER:?}" "${AUTH_STATE:?}"
case "$AUTH_STATE" in */|/var/lib/*/*) echo "REFUSE AUTH_STATE=$AUTH_STATE" ;;
  /var/lib/?*) case "$PGDB" in ''|*[!A-Za-z0-9_]*) echo "REFUSE PGDB=$PGDB" ;;
                 *) id -u "$AUTH_USER" >/dev/null && echo "names OK" ;; esac ;;
  *) echo "REFUSE AUTH_STATE=$AUTH_STATE" ;; esac
```

(`id -u` fails on the new primary until stage 2 step 5 creates the user; only blocks after that
step need the guard there.)

- `$CODEX_CA_DIR`: the live Codex authority CA directory named in
  [codex-credential-authority.md](codex-credential-authority.md) § 2 ("Where the live fleet's
  authority CAs are").
- `$FLEET_CA_BACKUP`: the root-only retired fleet-CA directory on `/mnt/hdd-storage` named in the
  CA table of [onboarding](onboarding-a-session-runner.md) Step 3.
- `$ARCHIVE_DIR`: the session archive directory on `/mnt/hdd-storage` (`VIBERPIT_ARCHIVE_HOME` /
  Settings → archive home).

## Holding the Codex authority

`systemctl mask` cannot be used: it fails when the unit file is a regular file in
`/etc/systemd/system` (as installed here), and `mask --force` would delete that file. Instead every
authority host gets a reversible **hold** drop-in, so the unit will not start, even at boot, unless
a marker file exists:

```bash
# Install once per host (stage 2 step 5), then daemon-reload:
install -d /etc/systemd/system/viberpit-codex-auth.service.d
printf '[Unit]\nConditionPathExists=/etc/viberpit/codex-auth.ACTIVE\n' \
  > /etc/systemd/system/viberpit-codex-auth.service.d/hold.conf
systemctl daemon-reload
```

- **Hold:** `rm -f /etc/viberpit/codex-auth.ACTIVE && systemctl disable --now viberpit-codex-auth.service`,
  then run the **hold check** below.
- **Release:** only after the other host passes the hold check:
  `touch /etc/viberpit/codex-auth.ACTIVE && systemctl enable --now viberpit-codex-auth.service`.
  Check: `systemctl is-active viberpit-codex-auth.service` → `active`.

**Hold check** — starts nothing; every line must print `ok`. Never probe a hold with
`systemctl start` (where the hold did not take, that starts a second authority), and do not read
`ConditionResult`: it is `no` for any unit that has never started, with or without the drop-in.

```bash
U=viberpit-codex-auth.service
systemctl show -p DropInPaths --value "$U" | tr ' ' '\n' \
  | grep -qx /etc/systemd/system/viberpit-codex-auth.service.d/hold.conf && echo ok   # drop-in loaded
systemctl cat "$U" | grep -qx 'ConditionPathExists=/etc/viberpit/codex-auth.ACTIVE' && echo ok
test ! -e /etc/viberpit/codex-auth.ACTIVE && echo ok                                 # no marker
[ "$(systemctl is-enabled "$U")" = disabled ] && echo ok
[ "$(systemctl is-active "$U")" = inactive ] && echo ok
```

A missing `ok` on either of the first two lines means the drop-in is absent, misnamed or not
reloaded (`systemctl daemon-reload`): fix that before going on.

At most one host may have the marker at any moment.

## Ground rules

- **One stage at a time, owner approval per stage.** Ask "Run stage N now?" before each; on no,
  stop. Only stage 3 stops sessions, and the owner is present for it.
- Tee every stage's output to `/tmp/primary-migration-<stage>.log`. Sanitized receipts (IDs,
  statuses, counts, SHAs; never prompts, tokens or env values) go to
  `~/.local/state/viberpit-cutover/` on the host they concern.
- Secrets move host-to-host as root, `0600`; never print, paste or commit them.
- **Never two credential authorities.** At no moment may both hosts mint Claude envelopes or both
  run `viberpit-codex-auth`. The new primary's Codex authority stays **held** (see "Holding the Codex authority") until
  stage 3 step 6.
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
   address only (no LAN listener). `pg_hba.conf`: `host $PGDB $PGDB <ip>/32 scram-sha-256`
   for the old primary, every worker and the new primary itself. Set `wal_level=logical` now, so
   stage 3 step 8 (reverse replication) needs no restart. Install the host-local priority
   drop-in (`/etc/systemd/system/postgresql@16-main.service.d/priority.conf`, see
   `deploy/README.md` § "Resource priority on a shared server"). Create role `$PGDB` and an
   empty database `$PGDB` with the old cluster's locale and encoding (resolve any collation
   version warning on the new cluster, do not copy it). Load the schema only:
   `pg_dump --schema-only -d "$PGDB"` on the old primary → `psql` on the new.
2. **Logical replication, old → new.** On the old primary set `wal_level=logical` (a Postgres
   restart: do it when nothing is mid-turn, it blips every daemon's DB pool) and run
   `CREATE PUBLICATION viberpit_move FOR ALL TABLES;` in `$PGDB`. On the new primary,
   `CREATE SUBSCRIPTION viberpit_move CONNECTION '…old primary…' PUBLICATION viberpit_move;`
   (the connecting role needs `REPLICATION` on the publisher). Expected: `pg_stat_subscription`
   streaming, the initial copy (66 GB here) completes, lag under 5 s at steady state.
   Logical replication does **not** carry sequences; stage 3 syncs them.

   **Schema freeze from here until the swap.** Logical replication does not carry DDL either,
   and every edge or daemon start on the old primary runs `init_db` reconcile, which can
   `ALTER TABLE … ADD COLUMN`. A deploy that changes the schema breaks the subscriber's apply
   worker, and lag never reaches 0. Either hold schema-changing deploys until stage 3, or, after
   any deploy: re-apply the changed DDL on the new primary (`pg_dump --schema-only -d "$PGDB"`
   from the old primary, apply the difference), then
   `ALTER SUBSCRIPTION viberpit_move REFRESH PUBLICATION;`. Watch `pg_stat_subscription` and
   the new primary's Postgres log for apply errors (`logical replication … error`) daily.
3. **Runtime.** The new primary's checkout at the currently deployed SHA, venv built, `web/dist`
   built. Install `viberpit.service`, `viberpit-deploy-controller.service`,
   `viberpit-health.timer` and the **local** `viberpit-daemon.service` template, all **not
   enabled**. The host's running worker daemon (remote template) keeps running. Install the repo's
   `deploy/*.service.d/priority.conf` drop-ins (see `deploy/README.md` § "Resource priority on a
   shared server") so CI runners cannot starve the edge.
4. **Env.** Build `/etc/viberpit/viberpit.env`, `daemon.env` and `daemon-endpoint.env` from the
   old primary's (copied root-to-root, `0600`; `daemon-endpoint.env` `0644`). Rewrite every
   value that names the old primary or its files:
   - `VIBERPIT_DB_URL` (all three files that carry it) → the new primary's local Postgres;
   - `VIBERPIT_PUBLIC_ORIGIN=https://viberpit.tail0dd570.ts.net` (the service name);
   - edge side (`viberpit.env`): `VIBERPIT_SESSIOND_ENDPOINT` (the daemon the edge dials) →
     `https://thready.tail0dd570.ts.net:9443`; `VIBERPIT_SESSIOND_SOCKET`, `VIBERPIT_SESSIOND_HOST`
     / `_PORT` if set; `VIBERPIT_SESSIOND_CLIENT_CERT`, `_CLIENT_KEY`, `_CLIENT_CA` → the new
     primary's edge client cert and bundle (step 6);
   - `VIBERPIT_FLEET_HOSTS`: the edge seeds these rows into whatever DB it opens. Rewrite the
     entries to the post-swap fleet, or remove the var (the registry rows replicate anyway);
   - Codex edge client: `VIBERPIT_CODEX_AUTHORITY_ENDPOINT` → the new primary's authority,
     `VIBERPIT_CODEX_AUTHORITY_CLIENT_CERT` / `_CLIENT_KEY` / `_CLIENT_CA` → the copied `codex-edge`
     identity (step 5);
   - daemon side: `VIBERPIT_SESSIOND_ENDPOINT=https://thready.tail0dd570.ts.net:9443` in
     `daemon-endpoint.env`; `VIBERPIT_SESSIOND_TLS_CERT` / `_TLS_KEY` / `_TLS_CA` → the new
     primary's files; role primary (omit `VIBERPIT_DAEMON_ROLE` or set `primary`).
   Then `grep -n 'dobby\|100.102.11.121' /etc/viberpit/*.env` must print nothing. Keep the same `VIBERPIT_MASTER_KEY` and session secret, so tokens and
   cookies stay valid. Keep the dedicated-env drop-in pattern for the daemon (onboarding runbook
   § "Env collision").
5. **Codex authority, held.** Per [codex-credential-authority.md](codex-credential-authority.md):
   the `$AUTH_USER` user, the pinned Codex binary, the real version/schema probe passing.
   Copy the live authority CA directory (`$CODEX_CA_DIR`, root `0700`) and
   `/etc/viberpit/codex-auth.env`; mint a **server cert for the new primary's name** from the
   existing `server-ca` (a fresh CA is trusted by no runner); copy the `codex-edge` client
   identity for the new edge; mint `codex-runner:<old primary>` if the allowlist or files lack it.
   On the old primary first: `touch /etc/viberpit/codex-auth.ACTIVE`, then install the hold
   drop-in (§ "Holding the Codex authority"); its running authority is unaffected. Confirm the
   first two lines of the hold check print `ok` there (drop-in loaded) and it is still `active`.
   On the new primary: install the unit and the hold drop-in **before** anything could start it,
   then **hold** it. Expected on the new primary: all five lines of the hold check print `ok`.
6. **Fleet CA.** Copy `ca3.pem`, `ca3.key`, `ca3.srl`, `ca.pem` and `ca-bundle.pem` to the new
   primary's `/etc/viberpit/tls` (root, key `0600`). Mint its server cert for
   `thready.tail0dd570.ts.net` (if its worker cert does not already cover it) and an edge client
   cert (`CN=edge`) with [onboarding](onboarding-a-session-runner.md) Step 3 Option A; verify
   each with `openssl verify -x509_strict -CAfile …`. Copy `$FLEET_CA_BACKUP` to
   `/var/lib/viberpit/ca-backup` on the new primary (root `0700`).
7. **Mount drop-ins, staged not applied.** Write (do not install or reload) the stage 3 step 5
   drop-ins under `/root/primary-migration/dropins/<host>/` for every host.
8. **Pre-warm rsync** of `~/.claude-accounts`, `~/.claude`, `~/avd-golden` and
   `$AUTH_STATE` to staging copies under
   `/home/tony/.primary-migration-staging/` on the new primary
   (`rsync -aHAX --delete`; `--numeric-ids` only where owner ids match, see stage 3 step 4).
   Never onto live paths: on a worker those are still
   SSHFS mounts of the old primary.
9. **Service name + rehearsal.** Tailscale admin console: define `svc:viberpit`, tag the new
   primary, grant the owner. Start the new edge on `:8788` against an **empty scratch database
   `${PGDB}_rehearsal`** — **never the subscriber `$PGDB`**: the edge writes at startup, and
   the replicated fleet rows would let it reach the live daemons. An empty DB is not enough on its
   own: the edge already holds a valid `CN=edge` client cert (step 6), so it must also have no way
   to name a daemon or the authority. Run it from a **separate rehearsal env file** (a copy of the
   step 4 `viberpit.env` with every `VIBERPIT_SESSIOND_*`, `VIBERPIT_FLEET_HOSTS` and
   `VIBERPIT_CODEX_AUTHORITY_*` line removed, `VIBERPIT_DB_URL` → `${PGDB}_rehearsal`), with
   `VIBERPIT_ASSISTANT_ENABLED=false` and automations and the Backlog Runner off. Before the owner
   touches the UI, assert `GET /api/fleet/hosts` returns an empty list; anything else → stop the
   edge. Serve it with
   `tailscale serve --service=svc:viberpit --https=443 http://127.0.0.1:8788`. Expected from the
   owner's phone: the UI loads at `https://viberpit.tail0dd570.ts.net` and `GET /api/me` returns
   the owner's login. Then stop the edge, remove the service serve, `DROP DATABASE
   ${PGDB}_rehearsal`, delete the rehearsal env file.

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
3. **Stop and disable.** On the old primary, stop **and disable** the primary-only units so a
   reboot during the soak cannot restart them (a second Codex authority, or an edge writing into
   what becomes the reverse-replication standby):
   `systemctl disable --now viberpit.service viberpit-deploy-controller.service viberpit-health.timer`;
   **hold** its Codex authority (§ "Holding the Codex authority"; all five hold-check lines `ok`).
   Then stop its
   `viberpit-daemon` (it returns as a worker in step 6). Then every worker's daemon and the new
   primary's worker daemon. Then `viberpit-mounts` on every host that has it.
4. **Data, with every writer stopped.**
   - Postgres: wait for `pg_stat_subscription` lag 0, then
     `ALTER SUBSCRIPTION viberpit_move DISABLE;`.
   - **Sync every sequence before the first write.** On the old primary generate the statements:
     `SELECT format('SELECT setval(%L, %s, %s);', schemaname || '.' || sequencename,
     coalesce(last_value, 1), last_value IS NOT NULL) FROM pg_sequences;` and run the output on
     the new primary.
   - `DROP SUBSCRIPTION viberpit_move;`
   - Verify: row counts of `sessions`, `session_events` and `ci_test_result` match on both
     sides. `SELECT schemaname, sequencename, last_value FROM pg_sequences ORDER BY 1, 2;` returns
     identical rows on both sides (the `sessions`/`session_events` ids are UUIDs and prove nothing
     about sequences). Then, on the new primary only, probe an integer-key table:
     `INSERT INTO ci_test_result (repo) VALUES ('migration-probe') RETURNING id;` succeeds with an
     id above the old maximum, then delete that row.
   - Files: run the load-and-guard (§ "Legacy names used below") on both hosts. Compare owners on both hosts: `id -u tony`, `id -g tony`, `id -u $AUTH_USER`,
     `id -g $AUTH_USER`. `$AUTH_USER` was created fresh on the new primary, so its ids likely
     differ. Then final `rsync -aHAX --delete` old → new **live** paths for `~/.claude-accounts`,
     `~/.claude`, `~/avd-golden` and `$AUTH_STATE`: add `--numeric-ids` only for a
     path whose owner ids match on both hosts; for any other path omit it and afterwards
     `chown -R <user>:<group>` the tree on the new primary (e.g.
     `chown -R "$AUTH_USER:$AUTH_USER" "$AUTH_STATE"`), then confirm modes
     (`stat -c '%U %G %a'`). The same rule applies to the stage 2 pre-warm copies. On the new
     primary, unmount its SSHFS mounts first so the live paths are local directories. Check `~/.claude/CLAUDE.md` is still the symlink into
     `~/.claude-accounts/shared/CLAUDE.md`, and the `~/.claude` git repo is intact.

   **GO / NO-GO (owner):** counts and sequences match, the probe passed, rsync exited 0, owners
   correct. **NO-GO** → on the old primary **release** its Codex authority, then
   `systemctl enable --now` its daemon, edge, deploy controller and health timer;
   restart mounts and daemons elsewhere; re-enable the timers paused in step 1; done. Until the new primary takes its first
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
   1. New primary: confirm the old primary's authority passes the hold check, then
      **release** the new primary's; then the daemon, the edge, the deploy controller.
   2. Old primary: mounts, then daemon. Workers: mounts, then daemon. New primary: the archive
      mount.
   3. Fleet registry: `PUT /api/fleet/hosts/<host>` for every changed endpoint, `sshHost` or
      `repoPath` (`PUT`, not `PATCH`).
   4. `restore_deploy` on each daemon; inspect every failed or replayed result; check
      `resume_recovery_status`. A lease denial can be correct if another host owns the session.
7. **Address.** Point `svc:viberpit` at the new primary's `:8787`. On the old primary,
   `tailscale serve :8443` → a static "moved to `https://viberpit.tail0dd570.ts.net`" page.
8. **Reverse replication for the soak.** On the new primary
   `CREATE PUBLICATION viberpit_back FOR ALL TABLES;` in `$PGDB`. On the old primary truncate
   its `$PGDB` tables (it is now the standby) and `CREATE SUBSCRIPTION viberpit_back …`. Add a
   root timer on the old primary that nightly rsyncs the new primary's store into the dated
   `*.pre-thready-…` copies.
9. **Resume.** Enable the **new primary's** `viberpit-health.timer` and deploy controller, and
   re-enable `viberpit-daemon-ensure.timer` on every worker (the old primary included). Do **not**
   re-enable anything disabled on the old primary in step 3. Then automations and the Backlog
   Runner.

Rollback after step 6 (the new primary has taken writes, so its data is now authoritative):

1. Pause and drain exactly as steps 1–2 (30-minute cap applies), `snapshot_deploy` on each daemon.
2. Stop as step 3, but on the new primary: `systemctl disable --now` its edge, deploy controller and
   health timer; **hold** its Codex authority (hold check all `ok`); stop every daemon and mount.
3. Files: run the load-and-guard on both hosts, then final `rsync -aHAX --delete` (same `--numeric-ids` / `chown` rule as step 4) from the new
   primary's **live** `~/.claude-accounts`, `~/.claude`, `~/avd-golden` and
   `$AUTH_STATE` into the old primary's `*.pre-thready-*` directories and its
   Codex state dir. The nightly copies are stale: the new primary may have rotated refresh tokens
   since, and an old `.credentials.json` would revive revoked tokens and kill accounts.
4. Postgres: if step 8 ran, wait for `viberpit_back` lag 0, then `ALTER SUBSCRIPTION viberpit_back
   DISABLE; DROP SUBSCRIPTION viberpit_back;` on the old primary and drop the publication on the
   new. If step 8 had not run yet, there is nothing to catch up from: `pg_dump -Fc "$PGDB"` on the
   new primary and restore it into a truncated `$PGDB` on the old. Either way, sync sequences
   new → old with the step 4 generator and compare `pg_sequences` on both sides — all before any
   old unit starts.
5. Undo the step 5 drop-ins on every host; unmount and move the old primary's `*.pre-thready-*`
   directories back into place.
6. On the old primary: **release** its Codex authority (the new primary's is held), then its daemon (role primary), edge, deploy controller and health timer. Then workers' mounts
   and daemons. `restore_deploy` + `resume_recovery_status` as in step 6; point `svc:viberpit`
   back at the old primary's `:8787` (or restore its `:8443` serve).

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

- [ ] Drop the reverse subscription and publication. `pg_dump -Fc "$PGDB"` on the old primary to
  `/mnt/hdd-storage/session-backups/${PGDB}-pre-thready-<date>.dump`; owner approves → `DROP
  DATABASE "$PGDB"` there. Its Postgres server stays if it hosts other databases.
- [ ] Disable and remove the old primary's edge, deploy controller, health timer and Codex
  authority units, the nightly rsync timer and its `tailscale serve :8443`. Delete the dated
  `*.pre-thready-*` copies only with owner approval.
- [ ] Repo PR: flip the default mount source in `deploy/bin-viberpit-mounts.sh` to the new primary
  and update the `deploy/viberpit-mounts.service` comments.
- [ ] Revisit `/etc/watchdog.conf` load thresholds on the old primary and install suitable ones on
  the new primary (`deploy/README.md` § "Hardware watchdog load thresholds").
- [ ] Update notes and memories that name the old primary as the edge.
- [ ] Archives (`$ARCHIVE_DIR`) stay on the old primary until the owner
  decides where they live.

---

## Receipt

