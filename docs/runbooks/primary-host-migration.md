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

## Stage map

| Spec stage | This runbook | Plan task |
|---|---|---|
| 1 — display | Stage 1 | B1 |
| 2 — build the new primary | Stage 2 | B2 |
| 3 — the swap | Stage 3 | B3 |
| Verification (§ Verification) | Stage 4 — verify and soak | B4 |
| 4 — archives (owner decision) | not a procedure; Stage 5 last item hands it back | B5 (hand-back) |
| 5 — clean-up | Stage 5 | B5 |

## Roles in this runbook

| Role | Meaning | 2026-12 migration |
|---|---|---|
| **old primary** | Runs the primary role today; becomes a worker | dobby, `100.102.11.121` |
| **new primary** | Takes the primary role | thready, `100.65.135.111` |
| **workers** | Other session runners; only their mount source and DB/authority addresses change | rocky, `100.69.70.109` (and the old primary, after the swap) |
| **display target** | The desktop that GUI windows from other hosts land on | dobby |
| **service name** | Host-independent tailnet name for the UI; follows the primary | `svc:viberpit` → `https://viberpit.tail0dd570.ts.net` |

Hostnames, paths and IPs in commands below are for this migration; substitute your own.

### Runtime checkouts (which tree each unit runs from)

| Host | Today | After the swap |
|---|---|---|
| old primary (dobby) | Hand-installed local daemon unit + host-local drop-ins (incl. `PYTHONPATH`), edge and controller, all from `/home/tony/GitHub/viberpit-deploy` | **Same daemon unit and drop-ins**, same checkout; only env changes (worker role). Edge/controller disabled. |
| new primary (thready) | Worker: `deploy/viberpit-daemon-remote.service`, from `/home/tony/GitHub/viberpit` | Local template, edge and controller from a **new** `/home/tony/GitHub/viberpit-deploy` (stage 2 step 3). `/home/tony/GitHub/viberpit` is left in place, unused by units. |
| other workers (rocky) | Remote template, `/home/tony/GitHub/viberpit` | Unchanged |

Never switch the old primary to `deploy/viberpit-daemon-remote.service`: that template runs
from `/home/tony/GitHub/viberpit`, which on dobby is a dev clone on whatever branch is checked out.

## Legacy names used below

Several identities keep their pre-rename names (deliberately not renamed, see
`.brand-ratchet.toml` entry `not-renamed`). This runbook names them through shell variables, each
derived from the live system rather than retyped.

**Capture them once, at the start of stage 2 before step 1, on the old primary**, while its Codex
authority unit is live and not held. A masked or uninstalled unit reports empty
`User=`/`StateDirectory=`, an empty `AUTH_STATE` would turn a later `rsync --delete` into a mirror
of all of `/var/lib`, and an empty `PGDB` makes `pg_dump -d ""` dump the wrong database. Never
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

Copy that file root-to-root to the same path on the new primary (create
`/root/primary-migration` there with `install -d -m 0700` first). **Every later block that uses
one of these names starts with this load-and-guard** (as root, on whichever host runs the block);
run it on the old primary right after capture. Proceed only when it prints `names OK`:

```bash
source /root/primary-migration/legacy-names.env
: "${PGDB:?}" "${AUTH_USER:?}" "${AUTH_STATE:?}"
case "$AUTH_STATE" in */|/var/lib/*/*) echo "REFUSE AUTH_STATE=$AUTH_STATE" ;;
  /var/lib/?*) case "$PGDB" in ''|*[!A-Za-z0-9_]*) echo "REFUSE PGDB=$PGDB" ;;
                 *) if [ -n "${NO_AUTH_USER_YET:-}" ] || id -u "$AUTH_USER" >/dev/null
                    then echo "names OK"; fi ;; esac ;;
  *) echo "REFUSE AUTH_STATE=$AUTH_STATE" ;; esac
```

On the new primary, `$AUTH_USER` does not exist until stage 2 step 5 creates it: for blocks
before that step run the guard there as `NO_AUTH_USER_YET=1` (set in the same root shell before
the block); from step 5 on, run it without.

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

## Staging and installing host files

Stage 2 never writes a live config path on any host. The new primary runs a **live worker daemon**
from `/etc/systemd/system/viberpit-daemon.service` and `/etc/viberpit/viberpit.env` (plus its
drop-ins): overwriting either in stage 2 would bring it up as a **second primary** on its next
restart (a deploy, `Restart=always`, the ensure timer, a reboot), minting Claude envelopes and
writing into the subscriber database. So:

- Stage 2 builds every new or changed file for a host under
  `/root/primary-migration/staged/<host>/` **on that host**, mirroring the absolute path
  (`…/staged/thready/etc/viberpit/viberpit.env` is the future `/etc/viberpit/viberpit.env`),
  root-owned, `/root/primary-migration` `0700`, each file at its final mode. Files to **delete**
  at install time are listed, one absolute path per line, in `/root/primary-migration/staged/<host>.remove`.
- **The new primary's live `/etc/viberpit/*.env` and its daemon unit and drop-ins stay untouched
  until stage 3 step 5.** The same holds on every other host.
- Stage 3 step 5 installs a host's staging tree with this block (as root, on that host). It
  saves every file it replaces or removes under `/root/primary-migration/originals/<host>/`
  first, and records every file it creates in `…/originals/<host>/new-files`:

```bash
H=$(hostname -s); S=/root/primary-migration/staged/$H; O=/root/primary-migration/originals/$H
if [ -e "$O/manifest" ]; then echo "REFUSE: already installed on $H (originals would be overwritten)"
else
  install -d -m 0700 "$O"; : > "$O/new-files"
  (cd "$S" && find . -type f -printf '%P\n') > "$O/manifest"
  while read -r f; do
    if [ -e "/$f" ]; then cp -a --parents "/$f" "$O/"; else echo "/$f" >> "$O/new-files"; fi
    install -D -o root -g root -m "$(stat -c %a "$S/$f")" "$S/$f" "/$f"
  done < "$O/manifest"
  if [ -f "$S.remove" ]; then
    while read -r f; do [ -e "$f" ] && cp -a --parents "$f" "$O/" && rm -f "$f"; done < "$S.remove"
  fi
  systemctl daemon-reload
fi
```

`<host>` is the host's `hostname -s` (`dobby`, `thready`, `rocky`).

- **Undo** (rollback of step 5, on that host):

```bash
H=$(hostname -s); O=/root/primary-migration/originals/$H
while read -r f; do rm -f "$f"; done < "$O/new-files"
(cd "$O" && find etc -type f -printf '%P\n') | while read -r f; do
  install -o root -g root -m "$(stat -c %a "$O/etc/$f")" "$O/etc/$f" "/etc/$f"; done
systemctl daemon-reload
```

## Ground rules

- **One stage at a time, owner approval per stage.** Ask "Run stage N now?" before each; on no,
  stop. Only stage 3 stops sessions, and the owner is present for it.
- Tee every stage's output to `/tmp/primary-migration-<stage>.log`. Sanitized receipts (IDs,
  statuses, counts, SHAs; never prompts, tokens or env values) go to
  `~/.local/state/viberpit-cutover/` on the host they concern.
- Secrets move host-to-host as root, `0600`; never print, paste or commit them. Checks on env
  files print file names (`grep -l`), never matching lines.
- **Never two credential authorities.** At no moment may both hosts mint Claude envelopes or both
  run `viberpit-codex-auth`. The new primary's Codex authority stays **held** (see "Holding the Codex authority") until
  stage 3 step 6.
- Never force-stop a turn to meet the window: **drain cap 30 minutes → abort** and reschedule.
- Nothing is deleted on the old primary until the soak ends and the owner approves.
- **rsync:** every copy below is written out literally, with a trailing `/` on both source and
  destination. The `tony`-owned trees are copied **as `tony`** (not root) to the receiver's
  **hostname** (`tony@thready`, `tony@dobby`): root on these hosts has no SSH trust to the
  others, and `known_hosts` holds the hosts by name, not by tailnet IP (both failed with
  `Host key verification failed` on 2026-12-02). First check
  `ssh -o BatchMode=yes tony@<receiver> true` exits 0. `$AUTH_STATE` is `0700` and owned by
  `$AUTH_USER`, so neither end can read or write it as `tony`: it moves **root-to-root through a
  tar pipe** (`sudo tar -C "$AUTH_STATE" -cpf - . | ssh tony@<receiver> 'sudo tar …'`,
  non-interactive sudo for `tony` on the receiver) into a fresh directory that is then swapped
  in, as written out below. Owner ids differ between hosts (`$AUTH_USER` was 982 on dobby, 979 on
  thready), so the receiver always runs `chown -R "$AUTH_USER:$AUTH_USER"` on it and confirms
  modes with `stat -c '%U %G %a'`.

---

## Stage 1 — new primary → display target (no outage)

Only needed if the new primary should open GUI windows on another host's desktop.

- [ ] Settings → Fleet → `<new primary>` → Display = "`<display target>`'s desktop".
- [ ] Start a session on the new primary that runs `xeyes`. Expected: the window opens on the
  display target and the chip reads `→ dobby: bridge up`. A fallback reason → follow
  [display-bridge.md](display-bridge.md) § 5. A server host may have no X client at all (thready
  had no `xeyes`, `xterm` or `tkinter`): any GUI program works, e.g. a Playwright Chromium
  (`~/.cache/ms-playwright/chromium-*/chrome-linux64/chrome --ozone-platform=x11
  --user-data-dir="$(mktemp -d)"`) with `DISPLAY=$XDG_RUNTIME_DIR/viberpit-bridge/X11
  XAUTHORITY=$XDG_RUNTIME_DIR/viberpit-bridge/xauth`. Without a working bridge it exits at once
  with "Missing X server"; with one it runs until closed.
- Rollback: set Display back to "Local".

---

## Stage 2 — build the new primary's side (no outage)

Nothing in this stage serves traffic, mints credentials or changes a live config path (§ "Staging
and installing host files").

0. **Names.** Capture the legacy names on the old primary and copy the file to the new primary
   (§ "Legacy names used below"). Run the load-and-guard on the old primary, and on the new
   primary with `NO_AUTH_USER_YET=1`; both print `names OK` before step 1.
1. **Postgres 16 on the new primary.** Install `postgresql-16` — the same major version as the
   old primary and as CI (the server suite runs against the GitHub runner's Postgres 16). A
   newer Ubuntu may only ship a newer major (26.04 "resolute" ships 18 only): add the official
   PGDG repository first with `sudo /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y`,
   then `apt-get install postgresql-16`. Copy the old primary's
   `postgresql@16-main.service.d/wait-for-tailnet.conf` with the new primary's tailnet IP (at boot
   Postgres otherwise binds loopback only when `tailscale0` is late). `listen_addresses` = the tailnet
   address only (no LAN listener). `pg_hba.conf`: `host $PGDB $PGDB <ip>/32 scram-sha-256`
   for the old primary, every worker and the new primary itself. Set `wal_level=logical` now, so
   stage 3 step 8 (reverse replication) needs no restart. Install the host-local priority
   drop-in (`/etc/systemd/system/postgresql@16-main.service.d/priority.conf`, see
   `deploy/README.md` § "Resource priority on a shared server"). Create role `$PGDB` and an
   empty database `$PGDB` with the old cluster's locale and encoding (resolve any collation
   version warning on the new cluster, do not copy it). Load the schema only:
   `pg_dump --schema-only --no-publications --no-subscriptions --no-privileges -d "$PGDB"` on the
   old primary → `psql -v ON_ERROR_STOP=1` on the new (with privileges, the dump's `GRANT` to the
   replication role fails on the new primary, where that role does not exist). To re-seed after a
   dropped subscription: `dropdb`, recreate as above, reload, and compare table, index,
   constraint and sequence counts with the old primary before `CREATE SUBSCRIPTION`.
2. **Logical replication, old → new.** On the old primary set `wal_level=logical` (a Postgres
   restart: do it when nothing is mid-turn, it blips every daemon's DB pool) and run
   `CREATE PUBLICATION viberpit_move FOR ALL TABLES;` in `$PGDB` — **only after** confirming
   every table has a primary key (this query must return no rows):
   `SELECT c.relname FROM pg_class c WHERE c.relkind IN ('r','p') AND c.relnamespace = 'public'::regnamespace AND NOT EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = c.oid AND i.indisprimary);`.
   A published table without a replica identity makes every `UPDATE`/`DELETE` on it **fail on
   the live publisher**. (All 83 tables had one on 2026-12-02.) On the new primary,
   `CREATE SUBSCRIPTION viberpit_move CONNECTION '…old primary…' PUBLICATION viberpit_move;`
   (the connecting role needs `REPLICATION` on the publisher). Use a **dedicated** role, not the
   app role every daemon holds: `CREATE ROLE viberpit_move_repl LOGIN REPLICATION PASSWORD …`
   (random, kept root-only in `/root/primary-migration/repl-password` and in the subscription),
   `GRANT USAGE ON SCHEMA public`, `GRANT SELECT ON ALL TABLES IN SCHEMA public`, and
   `ALTER DEFAULT PRIVILEGES FOR ROLE $PGDB IN SCHEMA public GRANT SELECT ON TABLES` to it; add a
   `pg_hba.conf` line for it from the new primary's `/32` and `systemctl reload` (no restart).
   Role, grants and publication can all be created before the restart; only the subscription
   needs `wal_level=logical` on the publisher. With the restart, also set
   `max_slot_wal_keep_size = 50GB` on the publisher: a stalled subscriber (e.g. after a schema
   change) otherwise makes the slot retain WAL without bound on the old primary's disk. If the
   cap is ever hit, the slot is invalidated: drop and re-create the subscription (a fresh
   initial copy) rather than raising the cap blindly. Expected: `pg_stat_subscription`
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
3. **Runtime checkout and units, staged.** On the new primary, as `tony`, create the deploy
   checkout `/home/tony/GitHub/viberpit-deploy` (`git clone` from the same GitHub remote the old
   primary's checkout uses, then `git checkout -B master <SHA>` and
   `git branch --set-upstream-to=origin/master master`) at the SHA the old primary's
   `/home/tony/GitHub/viberpit-deploy` runs (`git -C /home/tony/GitHub/viberpit-deploy rev-parse HEAD`
   there), build its own `.venv` (`pip install -e '.[server]'` inside it) and `web/dist`. Confirm
   `/home/tony/GitHub/viberpit-deploy/.venv/bin/python -c "import viberpit; print(viberpit.__file__)"`
   prints a path under `/home/tony/GitHub/viberpit-deploy`. Deploys do not update this checkout
   before the swap; stage 3 step 5 re-checks its SHA. The running worker daemon keeps running from
   `/home/tony/GitHub/viberpit`.

   Stage (do not install) under `/root/primary-migration/staged/thready/etc/systemd/system/`, from
   that checkout's `deploy/`, all at `0644`: `viberpit.service`, `viberpit-deploy-controller.service`,
   `viberpit-health.service`, `viberpit-health.timer`, the **local** `viberpit-daemon.service`
   (every one already names `/home/tony/GitHub/viberpit-deploy`), the repo's
   `viberpit.service.d/priority.conf`, `viberpit-daemon.service.d/priority.conf` and
   `viberpit-codex-auth.service.d/priority.conf` (`deploy/README.md` § "Resource priority on a
   shared server"), and the old primary's host-local edge and daemon drop-ins that still apply
   (review each: e.g. `viberpit.service.d/90-codex-auth.conf`, `remote.conf`, `loopback-bind.conf`,
   and the dedicated-env `viberpit-daemon.service.d/env-file.conf`, onboarding runbook § "Env
   collision"). Do not stage the old primary's `PYTHONPATH` line: the new checkout has its own venv.
   Stage the daemon's Codex runner drop-in as `viberpit-daemon.service.d/zz-codex-auth.conf`
   (`[Service]` / `EnvironmentFile=/etc/viberpit/codex-runner.env`), as on the old primary:
   drop-ins apply in name order, and `env-file.conf` resets `EnvironmentFile=`, so thready's
   existing `90-codex-auth.conf` would sort before the reset and lose `codex-runner.env`.
   Add both `/etc/systemd/system/viberpit-daemon.service.d/require-mounts.conf` and
   `/etc/systemd/system/viberpit-daemon.service.d/90-codex-auth.conf` to
   `/root/primary-migration/staged/thready.remove`.
4. **Env, staged.** Build the new primary's `viberpit.env`, `daemon.env`, `daemon-endpoint.env`,
   `codex-edge.env` and `codex-runner.env` under `/root/primary-migration/staged/thready/etc/viberpit/`
   from the old primary's (copied root-to-root; `0600`, `daemon-endpoint.env` `0644`). **The new
   primary's live `/etc/viberpit/*.env` is not touched.** Rewrite every value that names the old
   primary or its files:
   - `VIBERPIT_DB_URL` (every file that carries it) → the new primary's local Postgres;
   - `VIBERPIT_PUBLIC_ORIGIN=https://viberpit.tail0dd570.ts.net` (the service name);
   - edge side (`viberpit.env`): `VIBERPIT_SESSIOND_ENDPOINT` (the daemon the edge dials) →
     `https://thready.tail0dd570.ts.net:9443`; `VIBERPIT_SESSIOND_SOCKET`, `VIBERPIT_SESSIOND_HOST`
     / `_PORT` if set; `VIBERPIT_SESSIOND_CLIENT_CERT`, `_CLIENT_KEY`, `_CLIENT_CA` → the new
     primary's edge client cert and bundle (step 6);
   - `VIBERPIT_FLEET_HOSTS`: the edge seeds these rows into whatever DB it opens. Rewrite the
     entries to the post-swap fleet, or remove the var (the registry rows replicate anyway);
   - Codex clients (`codex-edge.env`, `codex-runner.env`): `VIBERPIT_CODEX_AUTHORITY_ENDPOINT` →
     `https://thready.tail0dd570.ts.net:8442`; the edge's `VIBERPIT_CODEX_AUTHORITY_CLIENT_CERT` /
     `_CLIENT_KEY` / `_CLIENT_CA` → the copied `codex-edge` identity (step 5);
   - daemon side: `VIBERPIT_SESSIOND_ENDPOINT=https://thready.tail0dd570.ts.net:9443` in
     `daemon-endpoint.env`; `VIBERPIT_SESSIOND_TLS_CERT` / `_TLS_KEY` / `_TLS_CA` → the new
     primary's files; role primary (omit `VIBERPIT_DAEMON_ROLE` or set `primary`).

   Also, learned on 2026-12-02:
   - **Do not copy** `VIBERPIT_DISPLAY_BRIDGE_ACCEPT_FROM` into the new primary's `daemon.env`: it
     belongs to the display target (the old primary keeps it as a worker).
   - **Do not stage** the old primary's edge `viberpit.service.d/remote.conf` if it still sets a
     legacy `…_SESSIOND_ENDPOINT` (dobby's pointed at rocky); the env file carries the real value.
   - **Carry the new primary's own worker keys** into its `daemon.env` (the dedicated daemon env
     replaces its old `viberpit.env` as the daemon's source): `HOME`, `PATH` (with the **new**
     checkout's `.venv/bin`), `VIBERPIT_HOST_NAME`, `VIBERPIT_CLAUDE_BIN`,
     `VIBERPIT_HOST_PLATFORMS`, `VIBERPIT_NATIVE_DISPLAY_ENABLED`, `VIBERPIT_ENABLE_XVFB` and any
     other host-specific tuning it had.
   - **Files the env names must exist on the new primary:** the GitHub App key
     (`VIBERPIT_GITHUB_APP_PRIVATE_KEY_PATH`) and the `gh` config dir (`VIBERPIT_GH_CONFIG_DIR`,
     `~/.config/viberpit/gh`, `0700` `tony`). Copy any that are missing, as `tony`.
   - Edit env copies with a tool that rewrites only the named keys and never prints values; check
     results with `sed -n 's|^VIBERPIT_DB_URL=[^@]*@\([^/]*\)/.*|\1|p'` (host only).

   Keep the same `VIBERPIT_MASTER_KEY` and session secret, so tokens and cookies stay valid. Then
   check that no key that must leave the old primary still points at it (other values, such as
   `VIBERPIT_FLEET_HOSTS` rows and the `codex-runner:<old primary>` allowlist entry, legitimately
   name it). This prints file names only and must print nothing:

   ```bash
   grep -lE '^(VIBERPIT_DB_URL|VIBERPIT_SESSIOND_ENDPOINT|VIBERPIT_CODEX_AUTHORITY_ENDPOINT|VIBERPIT_PUBLIC_ORIGIN)=.*(dobby|100\.102\.11\.121)' \
     /root/primary-migration/staged/thready/etc/viberpit/*.env
   ```

   Also stage the env changes for the **other hosts** on those hosts (same tree layout), to be
   installed in stage 3 step 5:
   - **old primary** (`…/staged/dobby/etc/viberpit/`): `daemon.env` with
     `VIBERPIT_DAEMON_ROLE=worker` and `VIBERPIT_DB_URL` → the new primary; `codex-runner.env`
     with the new authority endpoint. `daemon-endpoint.env` keeps
     `https://dobby.tail0dd570.ts.net:9443` (its own bind; unchanged). Its daemon unit and
     drop-ins (including the `PYTHONPATH` line and `env-file.conf`) are **kept as they are**.
   - **workers** (`…/staged/rocky/etc/viberpit/`): `viberpit.env` (the env their daemon reads)
     with `VIBERPIT_DB_URL` → the new primary; `codex-runner.env` with the new authority endpoint.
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
   (The new primary has no authority today, so this unit is new there, not a live path.)
   Create `$AUTH_USER` from the repo's `deploy/viberpit-codex-auth.sysusers`
   (`/usr/lib/sysusers.d/viberpit-codex-auth.conf`, `systemd-sysusers`); expect a different UID
   than on the old primary. Copy the old primary's installed unit file and the pinned binary
   at the path `VIBERPIT_CODEX_AUTHORITY_BIN` names (compare its `sha256sum` across hosts),
   refusing to overwrite any existing path.
   Then make sure `$AUTH_USER` can reach its files: every directory on the path to
   `VIBERPIT_CODEX_AUTHORITY_TLS_CERT` must be traversable by it. The legacy config path is a
   symlink to `/etc/viberpit`, so check that directory: `0755 root:root` as on dobby, not `0750 root:tony`
   (thready's, until 2026-12-03). Each env file and key keeps its own restrictive mode. Check with
   `sudo -u "$AUTH_USER" test -r "$(sudo sed -n 's/^VIBERPIT_CODEX_AUTHORITY_TLS_CERT=//p' /etc/viberpit/codex-auth.env)" && echo ok`.
   Holding the authority hides the problem until stage 3 step 6.1, where it fails with
   `VIBERPIT_CODEX_AUTHORITY_TLS_CERT is not readable`. After fixing it, run
   `systemctl reset-failed viberpit-codex-auth.service` before starting again: the crash loop
   trips the start-rate limit.
6. **Fleet CA.** Copy `ca3.pem`, `ca3.key`, `ca3.srl`, `ca.pem` and `ca-bundle.pem` to the new
   primary's `/etc/viberpit/tls` (root, key `0600`). Mint its server cert for
   `thready.tail0dd570.ts.net` (if its worker cert does not already cover it) and an edge client
   cert (`CN=edge`) with [onboarding](onboarding-a-session-runner.md) Step 3 Option A — or copy
   the old primary's existing `client.pem`/`client.key` (`CN=edge`, same CA; one edge identity
   instead of two, as done on 2026-12-02); verify
   each with `openssl verify -x509_strict -CAfile …`. Copy `$FLEET_CA_BACKUP` to
   `/var/lib/viberpit/ca-backup` on the new primary (root `0700`). New files only: the worker's
   live server cert, key and CA paths are not overwritten.
7. **Mount script and mount drop-ins.**
   - Reinstall the mount script on the new primary, every worker and the old primary.
     `viberpit-mounts.service` runs the installed copy `/home/tony/bin-viberpit-mounts.sh`, which
     deploys never refresh; an old copy ignores `VIBERPIT_MOUNT_SOURCE_HOST`,
     `VIBERPIT_MOUNT_PATH_SOURCES` and `VIBERPIT_MOUNT_OPTIONAL_PATHS`, and the old primary has no
     copy at all. With no new variable set, the new script behaves exactly as the old one, and
     the running mount units do not re-read it until their next start. From the host's deployed
     checkout (`/home/tony/GitHub/viberpit` on rocky and thready,
     `/home/tony/GitHub/viberpit-deploy` on dobby):
     `sudo install -m755 -o tony -g tony deploy/bin-viberpit-mounts.sh /home/tony/bin-viberpit-mounts.sh`,
     then `grep -q source_for /home/tony/bin-viberpit-mounts.sh && echo ok` → `ok`.
   - On the old primary, also install the unit, **not enabled**:
     `sudo install -m644 deploy/viberpit-mounts.service /etc/systemd/system/ && sudo systemctl daemon-reload`.
     Nothing requires it until stage 3 step 5 adds `require-mounts.conf`.
   - Stage (do not install) the stage 3 step 5 drop-ins under each host's
     `/root/primary-migration/staged/<host>/etc/systemd/system/`: the
     `viberpit-mounts.service.d/source.conf` per host, and on the old primary
     `viberpit-daemon.service.d/require-mounts.conf` (from `deploy/`). Contents in stage 3 step 5.
   - **Check every mount leg by the exact address its drop-in names**, as `tony`, on each
     mounting host: `ssh -o BatchMode=yes tony@<source IP> true` must exit 0 (the old primary and
     every worker → the new primary's IP; the new primary → the old primary's IP for the
     archives). `known_hosts` matches the name you typed: an entry under the hostname or FQDN does
     not cover the IP, and ssh then fails `Host key verification failed`, which sshfs reports
     only as `read: Connection reset by peer`. If it fails, add the IP entry with the key already
     trusted for that host's FQDN (`ssh-keygen -F <fqdn>`), after checking
     `ssh-keyscan -t ed25519 <IP>` serves the same key. On 2026-12-03 both dobby and rocky lacked
     thready's IP entry, which stopped the forced swap at dobby's mounts.
   - **Check the deploy controller's legs the other way**: as `tony` on the new primary,
     `ssh -o BatchMode=yes tony@<worker> true` must exit 0 for every worker, by the short name
     the controller uses (`tony@dobby`, `tony@rocky`). The old primary's key is in each worker's
     `authorized_keys`, the new primary's usually is not. If it fails with
     `Permission denied (publickey…)`, append the new primary's `~/.ssh/id_ed25519.pub` to that
     worker's `~/.ssh/authorized_keys`. On 2026-12-03 rocky lacked thready's key, so the first
     controller deploy after the swap failed `runners: rocky failed at fetch (rc=255)`.
8. **Pre-warm rsync** into staging copies on the new primary, never onto live paths (there they
   are still SSHFS mounts of the old primary). On the new primary first:
   `install -d -o tony -g tony -m 0700 /home/tony/.primary-migration-staging` and
   `install -d -m 0700 /var/lib/.primary-migration-staging` (same filesystems as the live paths,
   so stage 3 can `mv` them into place). Then on the old primary (ground rule "rsync"), as
   `tony`:

   ```bash
   rsync -aH --delete /home/tony/.claude-accounts/ tony@thready:/home/tony/.primary-migration-staging/.claude-accounts/
   rsync -aH --delete /home/tony/.claude/ tony@thready:/home/tony/.primary-migration-staging/.claude/
   rsync -aH --delete /home/tony/avd-golden/ tony@thready:/home/tony/.primary-migration-staging/avd-golden/
   ```

   and, after the load-and-guard prints `names OK` (root shell with the names loaded), the
   authority state root-to-root:

   ```bash
   sudo tar -C "$AUTH_STATE" -cpf - . | ssh tony@thready \
     "D=/var/lib/.primary-migration-staging/codex-auth; sudo rm -rf \"\$D.new\" &&
      sudo install -d -m 0700 \"\$D.new\" && sudo tar -C \"\$D.new\" -xpf - &&
      sudo chown -R '$AUTH_USER:$AUTH_USER' \"\$D.new\" && sudo rm -rf \"\$D\" && sudo mv \"\$D.new\" \"\$D\""
   ```

   (`$AUTH_USER` expands locally, from the loaded names, before the command is sent; `\$D` is
   left for the remote shell. The user name is the same on both hosts, the UID is not.)

   Repeat as often as useful before stage 3; each run shrinks the final delta.
9. **Service name + rehearsal.**
   - **Tailnet policy** (admin console → Access controls → JSON editor; edit, then Save, which
     validates): add `"tagOwners": {"tag:viberpit-primary": ["autogroup:admin"]}`,
     `"autoApprovers": {"services": {"svc:viberpit": ["tag:viberpit-primary"]}}`, and the grant
     `{"src": ["autogroup:member"], "dst": ["svc:viberpit"], "ip": ["443"]}`.
   - **Define the service** (Network → Services → Define Service): name `viberpit`, port
     `tcp:443`. Its name is `viberpit.tail0dd570.ts.net`.
   - **Tag the new primary** (Machines → `<new primary>` → ⋯ → *Convert to tagged machine…* →
     `tag:viberpit-primary`). A Service host must be a tagged device, and tagging moves the
     device's ownership from the user to the tag. Before tagging, confirm the new primary does
     **not** run Tailscale SSH (`tailscale debug prefs` → `"RunSSH": false`): with the default
     SSH rule (`dst: autogroup:self`) a tagged host would refuse every member's Tailscale SSH,
     which would cut the mounts, the display bridge and rsync. OpenSSH on port 22 is unaffected.
     Afterwards check that the fleet still shows the host healthy, the display bridge `up`, its
     mounts live, and any `tailscale serve` it already ran still answers. All held on
     2026-12-02.
   - **Rehearsal edge.** Start the new edge on `:8788` against an **empty scratch database
     `${PGDB}_rehearsal`** — **never the subscriber `$PGDB`**: the edge writes at startup, and
     the replicated fleet rows would let it reach the live daemons. An empty DB is not enough on
     its own: the edge already holds a valid `CN=edge` client cert (step 6), so it must also
     have no way to name a daemon or the authority. Worse, an edge whose role is not `worker` is
     a **refresh authority** (`viberpit.accounts.is_refresh_authority()`). On the new primary
     `~/.claude-accounts` is still the old primary's **live** store over SSHFS, so it would start
     a **second MCP-OAuth refresher** (and token sweep) on it, which is the failure that killed
     the aws-oauth grant. So run it from a **separate rehearsal env file**
     `/root/primary-migration/rehearsal.env` (`0600`): a copy of the staged `viberpit.env` with
     every `VIBERPIT_SESSIOND_*`, `VIBERPIT_FLEET_HOSTS`, `VIBERPIT_CODEX_AUTHORITY_*`,
     `VIBERPIT_GITHUB_APP_*`, `VIBERPIT_GH_*` and `VIBERPIT_ALERT_WEBHOOK` line removed, and
     `VIBERPIT_DB_URL` → `${PGDB}_rehearsal`, `HOME` and `VIBERPIT_HOME` → an **empty throwaway
     directory** (e.g. `/tmp/vp-rehearsal-home`, `tony` `0700`), `VIBERPIT_ARCHIVE_HOME` inside
     it, `VIBERPIT_DAEMON_ROLE=worker`, `VIBERPIT_MCP_OAUTH_REFRESH_ENABLED=false`,
     `VIBERPIT_ASSISTANT_ENABLED=false` and `VIBERPIT_CODEX_ENABLED=false`. Start it as a
     transient unit that installs nothing:

   ```bash
   systemd-run --unit=viberpit-rehearsal -p User=tony \
     -p EnvironmentFile=/root/primary-migration/rehearsal.env \
     -p WorkingDirectory=/home/tony/GitHub/viberpit-deploy \
     /home/tony/GitHub/viberpit-deploy/.venv/bin/uvicorn server.app:app --host 127.0.0.1 --port 8788 --no-proxy-headers
   ```

   Before the owner touches the UI, prove it can reach nothing: in `${PGDB}_rehearsal`,
   `SELECT count(*) FROM hosts` and `… FROM sessions` both return `0`, and the unit's main PID
   has no children (`pgrep -P "$(systemctl show -p MainPID --value viberpit-rehearsal)"`
   prints nothing). Anything else → `systemctl stop viberpit-rehearsal`. Loopback
   `GET /api/fleet/hosts` answers 401 (no tailnet identity), so it cannot serve as this check.
   Serve it with `tailscale serve --service=svc:viberpit --https=443 --bg http://127.0.0.1:8788`
   (without `--bg` the command blocks); it starts answering after roughly 20 s. Expected from
   any owner device: `https://viberpit.tail0dd570.ts.net/healthz` → 200,
   `GET /api/auth/me` → the owner's login with `"authMode":"tailscale"` (identity survives the
   service proxy), and the UI loads, empty. Then `systemctl stop viberpit-rehearsal`,
   `tailscale serve clear svc:viberpit`, `DROP DATABASE ${PGDB}_rehearsal`, and delete the
   rehearsal env file and the throwaway home. The service definition, the policy entries and the
   tag stay for stage 3.

Rollback: drop the subscription and the publication; delete `/root/primary-migration/staged/`,
the staging copies and the new deploy checkout; on the old primary
`rm /etc/systemd/system/viberpit-mounts.service && systemctl daemon-reload`. The reinstalled mount
script and the held authority unit can stay (inert). No live config path changed.

---

## Stage 3 — the swap (the one outage, owner present)

1. **Pause.** Deploy controller; `viberpit-health.timer` on the old primary;
   `viberpit-daemon-ensure.timer` on every worker and on the new primary; Backlog Runner and
   automations (UI kill switches).
2. **Drain.** `begin_drain` on every daemon; poll `drain_status` until `ready` with zero busy and
   zero condensing sessions. **If not ready within 30 minutes: abort** — undo step 1, reschedule.
   Then `snapshot_deploy` on each daemon; keep the snapshots privately under
   `/root/primary-migration/` (log IDs and statuses only).
3. **Stop and disable.** On the old primary, stop **and disable** the primary units so a reboot
   during the outage or soak cannot restart them as primary (a second Codex authority, or an edge
   writing into what becomes the reverse-replication standby):
   `systemctl disable --now viberpit.service viberpit-deploy-controller.service viberpit-health.timer`;
   **hold** its Codex authority (§ "Holding the Codex authority"; all five hold-check lines `ok`);
   then `systemctl disable --now viberpit-daemon.service` (it returns as a worker in step 6). Then
   every worker's daemon and the new primary's worker daemon (`systemctl stop`). Then
   `systemctl stop viberpit-mounts.service` on every host that has it (its `ExecStop` unmounts).
4. **Data, with every writer stopped.** Do the **files first** (move the pre-warmed copies into
   place, final rsync, owner and form checks), and the Postgres catch-up, sequence sync and
   `DROP SUBSCRIPTION` **last**, just before the GO/NO-GO: a file failure after the drop forces a
   fresh 66 GB initial copy before the next attempt (2026-12-03 attempt 3). A bare mountpoint can
   hide files a tool wrote before the mount existed (thready's `~/.claude` held three empty
   directories from its first `claude` run); the move block below sets such a directory aside
   instead of failing on `rmdir`.
   - Postgres: wait for `pg_stat_subscription` lag 0, then
     `ALTER SUBSCRIPTION viberpit_move DISABLE;`.
   - **Sync every sequence before the first write.** On the old primary generate the statements:
     `SELECT format('SELECT setval(%L, %s, %s);', schemaname || '.' || sequencename,
     coalesce(last_value, 1), CASE WHEN last_value IS NULL THEN 'false' ELSE 'true' END) FROM pg_sequences;`
     and run the output on the new primary. (Not `%s` of `last_value IS NOT NULL`: `format`
     renders that boolean as a bare `t`, so every line reads `setval(…, n, t)` and Postgres fails
     with `column "t" does not exist` — the 2026-12-02 attempt 1 rollback.)
   - `DROP SUBSCRIPTION viberpit_move;`
   - Verify: row counts of `sessions`, `session_events` and `ci_test_result` match on both
     sides. `SELECT schemaname, sequencename, last_value FROM pg_sequences ORDER BY 1, 2;` returns
     identical rows on both sides (the `sessions`/`session_events` ids are UUIDs and prove nothing
     about sequences). Then, on the new primary only, probe an integer-key table:
     `INSERT INTO ci_test_result (repo) VALUES ('migration-probe') RETURNING id;` succeeds with an
     id above the old maximum, then delete that row.
   - Files: run the load-and-guard (§ "Legacy names used below") on both hosts and compare owner
     ids (ground rule "rsync"). `$AUTH_USER` was created fresh on the new primary, so its ids
     likely differ.
   - **Move the pre-warmed copies into place** on the new primary, as root. Each live path must be
     an unmounted, empty directory (or, for `$AUTH_STATE`, absent or empty); `rmdir` refuses
     anything else, and the block stops at the first failure:

     ```bash
     ( set -e
       for d in .claude-accounts .claude avd-golden; do
         if mountpoint -q "/home/tony/$d"; then echo "STOP: /home/tony/$d still mounted"; exit 1; fi
         if [ -e "/home/tony/$d" ]; then rmdir "/home/tony/$d" 2>/dev/null || mv "/home/tony/$d" "/home/tony/$d.under-mount-$(date +%s)"; fi
         mv "/home/tony/.primary-migration-staging/$d" "/home/tony/$d"
       done
       if [ -e "$AUTH_STATE" ]; then rmdir "$AUTH_STATE"; fi
       mv /var/lib/.primary-migration-staging/codex-auth "$AUTH_STATE"
       echo "moved OK" )
     ```

     Proceed only on `moved OK`.

     (`/mnt/hdd-storage` is unmounted too and stays an empty mountpoint until step 6.)
   - **Final rsync** (a delta now), on the old primary as `tony` (ground rule "rsync"):

     ```bash
     rsync -aH --delete /home/tony/.claude-accounts/ tony@thready:/home/tony/.claude-accounts/
     rsync -aH --delete /home/tony/.claude/ tony@thready:/home/tony/.claude/
     rsync -aH --delete /home/tony/avd-golden/ tony@thready:/home/tony/avd-golden/
     ```

     then the authority state (small) root-to-root as a full replacement, from a root shell with
     the names loaded and `names OK`:

     ```bash
     sudo tar -C "$AUTH_STATE" -cpf - . | ssh tony@thready \
       "S='$AUTH_STATE'; sudo rm -rf \"\$S.new\" && sudo install -d -m 0700 \"\$S.new\" &&
        sudo tar -C \"\$S.new\" -xpf - && sudo chown -R '$AUTH_USER:$AUTH_USER' \"\$S.new\" &&
        sudo mv \"\$S\" \"\$S.prewarm\" && sudo mv \"\$S.new\" \"\$S\" && sudo rm -rf \"\$S.prewarm\""
     ```

     Then on the new primary apply the `chown`/`stat` rule, check `~/.claude/CLAUDE.md` has the
     same form as on the old primary (the symlink into `~/.claude-accounts/shared/CLAUDE.md` only
     if `viberpit memory move` was run there; on dobby, 2026-12-02, it had not been and the file is
     a regular file), and the `~/.claude` git repo is intact.

   **GO / NO-GO (owner):** counts and sequences match, the probe passed, every rsync exited 0,
   owners correct. **NO-GO** → on the old primary **release** its Codex authority, then
   **before any daemon starts there**, check whether step 5 already moved its directories aside
   (`ls -d /home/tony/*.pre-thready-*`); if so, undo that first (stop its daemon, `rmdir` each
   empty mountpoint, `mv "/home/tony/$d.pre-thready-20261202" "/home/tony/$d"` for all three). A
   daemon started over the empty replacement `~/.claude` resumes every session fresh and orphans
   its transcripts (the 2026-12-03 dobby NO-GO, #3637). Then
   `systemctl enable --now` its daemon, edge, deploy controller and health timer. On the new
   primary, if the copies were already moved into place, move them back first so the mountpoints
   are empty again:
   `for d in .claude-accounts .claude avd-golden; do mv "/home/tony/$d" "/home/tony/.primary-migration-staging/$d" && install -d -o tony -g tony "/home/tony/$d"; done; mv "$AUTH_STATE" /var/lib/.primary-migration-staging/codex-auth`;
   then `systemctl start viberpit-daemon.service` (still the untouched worker unit; its
   mounts come back with it via `require-mounts.conf`); restart mounts and daemons elsewhere;
   re-enable the timers paused in step 1; done. Until the new primary takes its first write, the
   old primary's data is still authoritative.

5. **Roles and mounts.** On the new primary, first confirm
   `git -C /home/tony/GitHub/viberpit-deploy rev-parse HEAD` equals the old primary's deployed SHA
   (if a deploy landed since stage 2: check out that SHA, rebuild `.venv` and `web/dist`). Then on
   every host run the install block (§ "Staging and installing host files"). What it installs:
   - **New primary:** the staged local `viberpit-daemon.service` replaces the worker unit;
     `env-file.conf` and `zz-codex-auth.conf` added; `90-codex-auth.conf` and
     `require-mounts.conf` removed; its
     staged edge, controller and health units; its staged env files (role primary). The
     `viberpit-mounts.service.d/source.conf` drop-in (archives stay on the old primary for now):
     ```ini
     [Service]
     Environment=VIBERPIT_MOUNT_PATHS=/mnt/hdd-storage
     Environment=VIBERPIT_MOUNT_SOURCE_HOST=tony@100.102.11.121
     Environment=VIBERPIT_MOUNT_OPTIONAL_PATHS=/mnt/hdd-storage
     ```
     Optional means a down old primary degrades archiving instead of failing the unit; the
     primary daemon keeps no `Requires=` on it.
   - **Old primary:** its existing daemon unit and drop-ins stay; only `daemon.env` (role worker,
     `VIBERPIT_DB_URL` → the new primary) and `codex-runner.env` change. Adds
     `viberpit-daemon.service.d/require-mounts.conf` and `viberpit-mounts.service.d/source.conf`:
     ```ini
     [Service]
     Environment=VIBERPIT_MOUNT_SOURCE_HOST=tony@100.65.135.111
     Environment="VIBERPIT_MOUNT_PATHS=/home/tony/.claude-accounts /home/tony/.claude /home/tony/avd-golden"
     Environment="VIBERPIT_MOUNT_COHERENT_PATHS=/home/tony/.claude-accounts /home/tony/.claude"
     ```
     (its desktop writes `~/.claude` through the mount, so it gets the coherent profile). Then
     **move** its local `~/.claude-accounts`, `~/.claude` and `~/avd-golden` aside so the
     mountpoints are empty — **never delete them**:
     `for d in .claude-accounts .claude avd-golden; do mv "/home/tony/$d" "/home/tony/$d.pre-thready-20261202" && install -d -o tony -g tony "/home/tony/$d"; done`.
   - **Workers:** `viberpit-mounts.service.d/source.conf`:
     ```ini
     [Service]
     Environment=VIBERPIT_MOUNT_SOURCE_HOST=tony@100.65.135.111
     Environment=VIBERPIT_MOUNT_PATH_SOURCES=/mnt/hdd-storage=tony@100.102.11.121
     Environment=VIBERPIT_MOUNT_OPTIONAL_PATHS=/mnt/hdd-storage
     ```
     and their env (`VIBERPIT_DB_URL` → the new primary).
   - **Every host:** `VIBERPIT_CODEX_AUTHORITY_ENDPOINT` (runner env, and the new primary's edge
     env) → `https://thready.tail0dd570.ts.net:8442`.

   After installing, re-run the step-4 key check of stage 2 against the env files each host's
   units actually **load**, not the `/etc/viberpit/*.env` glob. On the new primary and the other
   workers, list them with
   `for u in $(systemctl list-unit-files 'viberpit*' --no-legend | awk '{print $1}'); do systemctl show -p EnvironmentFiles --value "$u"; done | awk 'NF{print $1}' | sed 's/^-//' | sort -u`.
   On the old primary, check only its worker daemon's `daemon.env` and `codex-runner.env` (its
   `daemon-endpoint.env` is its own bind and its edge `viberpit.env` is unused). A stray, unloaded
   file is not live config: rocky keeps an old copy of dobby's `daemon.env`
   (`VIBERPIT_SESSIOND_ENDPOINT=…dobby…`) that its daemon never reads, and the glob rolled back
   the 2026-12-03 attempt 4 after the subscription was dropped. On the new
   primary, `systemctl show -p EnvironmentFiles --value viberpit-daemon.service` must list
   `/etc/viberpit/daemon-endpoint.env`, `/etc/viberpit/daemon.env` **and**
   `/etc/viberpit/codex-runner.env`; a missing one → fix the drop-in names before step 6.

   **Stamp the old primary's sessions with its name** in the new primary's `$PGDB`, before step 6
   starts the new primary's daemon:
   `UPDATE sessions SET host = 'dobby' WHERE host IS NULL;`. A NULL `sessions.host` means "the
   primary": `FleetOrchestrator` routes it to whichever host is the primary now
   (`rec.host or self._primary`). The old primary's sessions are usually unstamped, but their
   worktrees, transcripts and recovery refs stay on the old primary's disk. Skip the stamp and the
   new primary tries to resume them where the worktree does not exist (`worktree.missing`, and
   `resume_recovery_status` gives up). On 2026-12-03, 107 sessions were unstamped (1 live,
   106 ended or archived).
   Check: `SELECT count(*) FROM sessions WHERE host IS NULL;` → `0`. The stamp stays correct
   after a rollback, because rows name dobby explicitly.

   **If step 5 fails partway** (before step 6.1 releases the new authority; no write has reached
   the new primary): on every host where the install block ran, run its **undo** block; on the old
   primary, for each of the three directories, `rmdir` the empty mountpoint (it is not mounted
   yet) and `mv "/home/tony/$d.pre-thready-20261202" "/home/tony/$d"`. **If `rmdir` fails, the
   directory is not empty:** a Claude process running outside the stopped daemon wrote into it
   while the real one was aside. Never leave the real directory aside. Move the stray directory to
   `"/home/tony/$d.stray-$(date +%s)"`, restore the real one, then merge the strays back by hand.
   New files can be copied over (`rsync -a --ignore-existing`); a transcript `.jsonl` present on
   both sides holds only appended lines and must be appended, not overwritten; freshly generated
   config (`.credentials.json`, `settings.json`) must not replace the real files. Before the next
   attempt, re-sync the new primary's staged `~/.claude`. A final rsync with `--delete` copies
   whatever is live, a stub included. In the 2026-12-03 attempt 4 the `rmdir` failed silently, which
   left dobby's real `~/.claude` aside for 25 minutes. Then also run
   `sudo systemctl disable viberpit-mounts.service` there (a no-op unless it was enabled);
   `systemctl daemon-reload` everywhere; then the **NO-GO** path above (old primary's authority released, its daemon, edge,
   controller and health timer `enable --now`).

6. **Start**, in order:
   1. New primary: confirm the old primary's authority passes the hold check, then
      **release** the new primary's (§ "Holding the Codex authority"); then
      `systemctl enable --now viberpit-daemon.service`, then
      `systemctl enable --now viberpit.service viberpit-deploy-controller.service`. Enabled, so a
      reboot during the soak comes back as the primary.
   2. Old primary: `systemctl enable --now viberpit-mounts.service`, then
      `systemctl enable --now viberpit-daemon.service`. Workers: the same `enable --now`, mounts
      then daemon, even if step 3 only stopped them: a worker left `disabled` stays down after its
      next reboot (rocky, 2026-12-03 → 2026-12-12). New primary:
      `systemctl enable --now viberpit-mounts.service` (the archive mount).
      Verify the mounts **as `tony`**:
      `sudo -u tony mountpoint -q /home/tony/.claude-accounts && echo ok`. Root gets
      `Permission denied` on another user's sshfs mount (FUSE without `allow_other`), so a root
      `mountpoint` reports a live mount as missing.
   3. Fleet registry (`PUT`, not `PATCH`):
      1. Record the current `dobby` and `thready` rows first (`GET /api/fleet/hosts`; keep their
         `sshHost` and `repoPath` in `/root/primary-migration/fleet-rows-before.json`): rollback
         step 6 restores them.
      2. On the new primary confirm the edge's user can reach the old primary:
         `sudo -u tony ssh -o BatchMode=yes tony@100.102.11.121 true` exits 0.
      3. `PUT /api/fleet/hosts/dobby` with
         `{"sshHost": "tony@100.102.11.121", "repoPath": "/home/tony/GitHub/viberpit-deploy"}`.
      4. `PUT /api/fleet/hosts/thready` with
         `{"sshHost": "", "repoPath": "/home/tony/GitHub/viberpit-deploy"}`: an empty string stores
         NULL, i.e. local (JSON `null` is ignored).
      5. Any other changed endpoint the same way; other workers keep
         `repoPath` `/home/tony/GitHub/viberpit`.

      dobby may show unit-drift warnings on deploys from now on (its hand-made daemon unit differs
      from the template): expected.
   4. `restore_deploy` on each daemon; inspect every failed or replayed result; check
      `resume_recovery_status`. A lease denial can be correct if another host owns the session.
      Make the RPC calls (`server.ipc.client.DaemonClient`) with the deploy checkout's
      interpreter, `/home/tony/GitHub/viberpit-deploy/.venv/bin/python`. The system `python3`
      has no `httpx`, and every call fails with `ModuleNotFoundError` before reaching a daemon.
      That happened to the 2026-12-03 finish, which then had to re-run the restore.
7. **Address.** On the new primary (the tagged service host):
   `tailscale serve --service=svc:viberpit --https=443 --bg http://127.0.0.1:8787`; check
   `https://viberpit.tail0dd570.ts.net/api/auth/me` returns the owner. On the old primary,
   `tailscale serve :8443` → a static "moved to `https://viberpit.tail0dd570.ts.net`" page.
8. **Reverse replication for the soak.** On the new primary
   `CREATE PUBLICATION viberpit_back FOR ALL TABLES;` in `$PGDB`. On the old primary truncate
   its `$PGDB` tables (it is now the standby) and `CREATE SUBSCRIPTION viberpit_back …`. Add a
   root timer on the old primary that nightly rsyncs the new primary's store into the dated
   `*.pre-thready-…` copies.
9. **Resume.** `systemctl enable --now viberpit-health.timer` on the **new primary** (its daemon,
   edge and controller were enabled in step 6), and re-enable `viberpit-daemon-ensure.timer` on
   every worker (the old primary included). On every worker confirm
   `systemctl is-enabled viberpit-mounts.service viberpit-daemon.service` prints `enabled` twice. Do **not** re-enable anything disabled on the old
   primary in step 3 other than its daemon (step 6). Then automations and the Backlog Runner.

Rollback after step 6 (the new primary has taken writes, so its data is now authoritative):

1. Pause and drain exactly as steps 1–2 (30-minute cap applies), `snapshot_deploy` on each daemon.
2. Stop on the new primary:
   `systemctl disable --now viberpit.service viberpit-deploy-controller.service viberpit-health.timer viberpit-daemon.service`;
   **hold** its Codex authority (hold check all `ok`). Stop every other daemon and every
   `viberpit-mounts.service`.
3. Files: run the load-and-guard on both hosts, then on the new primary as `tony` (ground rule
   "rsync"; the receiver is now the old primary):

   ```bash
   rsync -aH --delete /home/tony/.claude-accounts/ tony@dobby:/home/tony/.claude-accounts.pre-thready-20261202/
   rsync -aH --delete /home/tony/.claude/ tony@dobby:/home/tony/.claude.pre-thready-20261202/
   rsync -aH --delete /home/tony/avd-golden/ tony@dobby:/home/tony/avd-golden.pre-thready-20261202/
   ```

   and the authority state root-to-root, replacing the old primary's copy (root shell with the
   names loaded and `names OK`):

   ```bash
   sudo tar -C "$AUTH_STATE" -cpf - . | ssh tony@dobby \
     "S='$AUTH_STATE'; sudo rm -rf \"\$S.new\" && sudo install -d -m 0700 \"\$S.new\" &&
      sudo tar -C \"\$S.new\" -xpf - && sudo chown -R '$AUTH_USER:$AUTH_USER' \"\$S.new\" &&
      sudo mv \"\$S\" \"\$S.pre-rollback\" && sudo mv \"\$S.new\" \"\$S\""
   ```

   The nightly copies are stale: the new primary may have rotated refresh tokens since, and an
   old `.credentials.json` would revive revoked tokens and kill accounts.
4. Postgres, all before any old unit starts:
   - If step 8 ran: wait for `viberpit_back` lag 0, then `ALTER SUBSCRIPTION viberpit_back
     DISABLE; DROP SUBSCRIPTION viberpit_back;` on the old primary and
     `DROP PUBLICATION viberpit_back;` on the new.
   - If step 8 had not run: the old primary's `$PGDB` is the stale pre-swap copy. **Drop and
     recreate it, then do a full restore** (not a data-only load). On the new primary:
     `sudo -u postgres pg_dump -Fc -d "$PGDB" > /root/primary-migration/rollback.dump`; copy it
     root-to-root to the same path on the old primary; there, as root:

     ```bash
     sudo -u postgres dropdb "$PGDB"
     sudo -u postgres createdb -O "$PGDB" -T template0 -E <encoding> --locale=<locale> "$PGDB"   # as in stage 2 step 1
     sudo -u postgres pg_restore -d "$PGDB" --no-owner --role="$PGDB" < /root/primary-migration/rollback.dump
     ```

   - Either way, sync sequences new → old with the step 4 generator and compare `pg_sequences`
     on both sides.
5. Undo step 5 on every host (its **undo** block). On the old primary, for each of the three
   directories: `umount` if mounted, `rmdir` the empty mountpoint, and
   `mv "/home/tony/$d.pre-thready-20261202" "/home/tony/$d"`. On the new primary, move its local
   copies aside (never delete) so its worker mounts get empty mountpoints:
   `for d in .claude-accounts .claude avd-golden; do mv "/home/tony/$d" "/home/tony/$d.post-primary-<date>" && install -d -o tony -g tony "/home/tony/$d"; done`.
   On the old primary also `sudo systemctl disable viberpit-mounts.service`: its script defaults
   the source to dobby, so a reboot would SSHFS-mount dobby's own store over itself.
6. On the old primary: **release** its Codex authority (the new primary's is held), then
   `systemctl enable --now viberpit-daemon.service` (role primary again after the undo), then
   `systemctl enable --now viberpit.service viberpit-deploy-controller.service viberpit-health.timer`.
   On the new primary: `systemctl enable --now viberpit-daemon.service` (the restored worker unit;
   its mounts come back via `require-mounts.conf`). Then workers' mounts and daemons.
   `restore_deploy` + `resume_recovery_status` as in step 6. Fleet rows, from
   `fleet-rows-before.json`: `PUT /api/fleet/hosts/dobby` with `{"sshHost": ""}` (local again) and
   its recorded `repoPath`; `PUT /api/fleet/hosts/thready` with its recorded `sshHost` and
   `"repoPath": "/home/tony/GitHub/viberpit"`;
   on the new primary `tailscale serve clear svc:viberpit`, and on the old primary restore its
   `:8443` serve (`tailscale serve --bg --https=8443 http://127.0.0.1:8787`); clients use the old
   URL until the next attempt. Do not point the service at the old primary: a Service host must be
   a tagged device, and tagging a user-owned desktop just for a rollback changes its ownership.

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


### 2026-12-02 / 03 — dobby → thready, stages 1–2 (America/New_York)

All hosts ran `86d4e153` (controller rollout, no failed restores).

- **Stage 1:** thready's Display was already "dobby's desktop" (since 2026-11-25); bridge `up`
  on both legs. A Playwright Chromium window from thready connected through the bridge.
- **Stage 2:**
  - **Step 0.** Names were captured and guarded on both hosts.
  - **Step 1.** Postgres 16.16 came from PGDG on thready (Ubuntu 26.04). It binds the tailnet
    address, has `wal_level=logical` and the `wait-for-tailnet` and priority drop-ins, and the
    schema loaded with 83/83 tables.
  - **Step 2.** The replication role, grants and `viberpit_move` publication were created on
    dobby; every table has a primary key. The owner chose not to wait for an idle fleet: dobby's
    Postgres restarted with `wal_level=logical` and `max_slot_wal_keep_size = 50GB` at 20:55 with
    5 sessions mid-turn. It was back in 2.8 s; all three daemons kept their PIDs and all 13
    sessions matched the pre-restart snapshot. Six one-off WARNINGs (pm-sync tick, push routing,
    fleet probe, rocky auto-name) recovered on their next run. The subscription's initial copy
    finished in under 15 minutes, with all 83 tables `r`. Exact row counts of every table matched
    on both hosts, including 13,517,357 `ci_test_result` rows: 11 GB on thready against 61 GB on
    dobby, the difference being bloat. The slot is `reserved` with only kB retained.
  - **Step 3.** thready got `/home/tony/GitHub/viberpit-deploy` on `master` at `86d4e153`, with
    its own venv and `web/dist`; its units are staged.
  - **Step 4.** Env is staged for thready (primary), dobby (worker) and rocky. The key check was
    clean, and the `gh` config dir was copied to thready.
  - **Step 5.** thready's Codex authority is installed and held (5/5 `ok`). It has a new
    thready server cert from the live authority server CA, the same pinned binary hash as dobby
    (`f8786262…`), and authority-user UID 979 against dobby's 982. dobby has the hold drop-in
    plus its marker; its authority's PID is unchanged.
  - **Step 6.** `ca3` files and the existing `CN=edge` client cert were copied (verified
    against `ca3`), and the CA backup went to `/var/lib/viberpit/ca-backup`.
  - **Step 7.** The mount script was reinstalled on all three hosts; dobby's mounts unit is
    installed and disabled. Mount drop-ins are staged.
  - **Step 8.** The pre-warm copy finished (account store 2.1 G, `~/.claude` 22 G,
    `avd-golden` 3.2 G, authority state 84 files). dobby's `~/.claude/CLAUDE.md` is a regular
    file; `viberpit memory move` was never run.
  - **Step 9.** The policy entries were saved and `svc:viberpit` defined. thready was tagged
    `tag:viberpit-primary`, after which the fleet stayed healthy, the bridge `up`, mounts live
    and thready's own `:443` serve still answered. The rehearsal edge ran with 0 hosts,
    0 sessions and no children. The service gave `healthz` 200 and `/api/auth/me` returned the
    owner over Tailscale auth, and the UI loaded in the owner's Chrome. Everything was torn
    down; the service definition, policy and tag remain.

### 2026-12-02 / 03 — dobby → thready, stage 3 (America/New_York)

thready has been the primary since **2026-12-03 10:13**, on `36a6d40e` on all three hosts. Five
gated attempts failed before any role went live, and each one undid cleanly. Each failure fixed
this runbook:

| Attempt | Failed at | Cause → fix |
|---|---|---|
| 1 (12-02 21:47) | step 4, sequence sync | `format('%s', bool)` rendered `t` → `column "t" does not exist`; generator fixed (#3631) |
| 2 (12-02 22:23) | step 2, drain | not ready within the 30-minute cap; clean abort |
| 3 (12-03 07:45) | step 4, files | thready's bare `~/.claude` mountpoint was not empty; files moved before the subscription drop (#3631) |
| 4 (12-03 08:11) | step 5, key check | the `/etc/viberpit/*.env` glob matched a stray unloaded file on rocky; check now reads the loaded env files (#3638) |
| 5 (12-03 08:36) | step 5, move aside | an earlier undo had left a non-empty `~/.claude.pre-thready-20261202`; NO-GO now restores the aside dirs first (#3640, #3641) |

- **Forced swap (09:23–09:36).** The owner stopped waiting for a quiet fleet. The watcher
  stopped, ViberPit was shut down on every host (09:26–09:30; dobby's daemon drained one turn
  for its 3-minute cap and wrote a recovery ref), and the swap ran without the gate or auto-undo
  (`/root/primary-migration/b3-force.py`).
  - **Step 4:** caught up at `32A/B35D4B58`. The files moved into place and were verified
    (`~/.claude` HEAD `c276ba73` on both). All 83 tables and every sequence matched, and the
    integer-key probe passed.
  - **Step 5:** installed on all three hosts, with dobby's dirs moved aside, the fleet rows
    updated and the key check clean.
  - It stopped at dobby's `viberpit-mounts.service`: dobby and rocky had thready's host key under
    its FQDN only, not under the IP the drop-in uses. Now a stage 2 step 7 check.
- **Finish (10:05–10:13).** The missing `known_hosts` IP entries were added on dobby and rocky
  (key checked against the trusted FQDN entry). 3 + 3 files written to dobby's aside
  `.claude-accounts` and `.claude` after the final rsync were carried over (`--update`).
  - **Step 6.1** failed once: thready's `/etc/viberpit` was `0750 root:tony`, so the authority
    user could not read its cert. It is now `0755 root:root` (stage 2 step 5). The authority,
    daemon, edge and controller then came up. dobby and rocky started as workers with their
    mounts from thready.
  - **Restore:** the first `restore_deploy` round ran under the system `python3` and failed on
    `httpx` (step 6.4 note). The rerun under the deploy venv found nothing to restore on any host.
    `resume_recovery_status` gave up on `8df6adaf`, the session mid-turn at shutdown: an unstamped
    old-primary session the new primary could not find a worktree for. The cause is now a step 5
    check.
  - **Step 7:** `https://viberpit.tail0dd570.ts.net/api/auth/me` returned the owner at 10:12:55,
    and dobby's `:8443` now shows the moved notice.
  - **Step 9:** the health timer is enabled on thready and the ensure timer on rocky.
- **Stage 4 so far (10:30).**
  - `healthz` is `ok` at the service URL, and every host runs `36a6d40e`.
  - Torn reads and corruptions are 0 on all three hosts.
  - dobby's daemon logged no credential mint after the swap; tokens are pushed from thready.
  - The first controller deploy from thready (11:21) updated thready and dobby but failed
    `runners: rocky failed at fetch (rc=255)`: thready's key was not in rocky's
    `authorized_keys`. The fix is now a stage 2 step 7 check.
  - The remaining Stage 4 items (fresh turns per host, reauth, the latency check, client
    re-pointing) and the 7-day soak are open.
- **Still open from stage 3:** step 8 (reverse replication `viberpit_back`, and the nightly rsync
  timer on dobby) and stamping the NULL-host sessions as `dobby`. Until step 8 runs, rollback
  uses the dump/restore path. dobby's `ccswitch` database is the stale pre-swap copy, and its
  `viberpit_move` publication is still in place.
