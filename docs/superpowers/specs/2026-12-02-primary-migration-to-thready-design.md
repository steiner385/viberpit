# Move the ViberPit primary from dobby to thready

Status: design, approved approach "staged, one outage" (owner, 2026-12-02).

## Intent

dobby is the owner's desktop. Today it is also the whole ViberPit primary, and that is a
resource drain on a 16-core, 19 GB machine whose root disk is 81% full. thready (128 cores,
247 GB RAM, already a fleet worker since 2026-11-25) is being repositioned as the fleet's
**workhorse server**. The goal is to free dobby to be a desktop first.

End state:

- **thready is the primary.** It runs the edge, the deploy controller, the primary daemon,
  Postgres, the canonical account store and shared `~/.claude`, both credential authorities
  (Claude in the primary daemon, Codex in `viberpit-codex-auth`), the mTLS signing CA and the
  health watchdog.
- **dobby is a worker runner** (`VIBERPIT_DAEMON_ROLE=worker`). It still runs sessions and
  mounts the account store, `~/.claude` and archives from thready over SSHFS, as rocky does today.
- **dobby is the display target** for both rocky and thready, so GUI windows opened by sessions
  on either host appear on dobby's desktop through the existing display bridge
  (`docs/runbooks/display-bridge.md`).

Success: dobby's ViberPit footprint drops to one worker daemon plus its sessions; the UI,
sessions, deploys, reauth and Codex all work against thready; rocky and dobby are unchanged
apart from the direction of their mounts and their edge/DB address.

## Goals, non-goals, anti-goals

Goals
- The entire primary role moves; nothing primary-only stays behind on dobby (see "Why the edge
  cannot move alone").
- Only one stage stops sessions, and that window is short and drained, never forced.
- Every stage has its own rollback to the stage before it.
- Runbooks and docs are updated so "dobby is the primary/master" stops being stated as fact.

Non-goals
- dobby's non-ViberPit services (`pr-dashboard`, `verdaccio`, `sort-it`, `vn-studio`, KinDash
  timers, the rclone Drive mount, `tailscale serve :8420`). They stay; moving any is a separate ask.
- Renaming Unix users, DB roles, the `ccswitch-auth` authority user or legacy paths.
- Moving historical session worktrees or rewriting persisted session `cwd` values.
- New product features. This is an ops migration plus doc/runbook edits; code changes only where
  the cutover proves a host assumption (none known — see "Code survey").

Anti-goals (a failure even if it "works")
- Two credential authorities live at once (constitution II): any window where both dobby and
  thready mint Claude envelopes, or both run `viberpit-codex-auth`, or a session's account dir is
  written from both sides of a split.
- The account store or Postgres data reaching thready stale (e.g. a Postgres copy taken while
  writers ran; an rsync of `.claude-accounts` while sessions rotate tokens).
- Lost sessions: any live session at cutover must be restored or verifiably archived, as in the
  2026-09-07 canonical cutover receipt.
- The edge on thready starved by thready's ~30 GitHub Actions runner users.

## Why the edge cannot move alone

The server assumes the primary has the account store on local disk:

- Reauth runs on the master because the credential dir must be local; `flock` does not work
  across SSHFS (ledger corruption, 2026-08-22). `server/app.py` `_build_reauth_facade`.
- The primary daemon is the sole Claude credential authority and the token-refresh sweep
  (`server/sessions/claude_authority.py`, `src/viberpit/credential_envelope.py`).
- `server/localstate.py` refuses SQLite state on a network mount; the edge's local files are
  local only because the edge runs where the store lives.

So edge, primary daemon and account store move together.

## Code survey

64 non-test references to "dobby" in `server/`, `src/`, `web/src`. None select the primary by
hostname; they are comments, docstrings and incident notes. Role is set by
`VIBERPIT_DAEMON_ROLE`, the fleet registry, `VIBERPIT_PUBLIC_ORIGIN`, `VIBERPIT_SESSIOND_ENDPOINT`
and per-host mount config. The builder should confirm this during the plan (grep plus a check of
`deploy/` scripts, `scripts/viberpit-health-check.sh` and `deploy/bin-viberpit-mounts.sh`, which
hardcode the mount *source* host). Docstrings that state "dobby is the master" as a current
fact should be reworded to "the primary" as part of the doc pass.

## Current state (measured 2026-12-02)

| Thing | Where today | Notes |
|---|---|---|
| Edge `viberpit.service` | dobby, `:8787`, `tailscale serve` → `https://dobby.tail0dd570.ts.net:8443` | `VIBERPIT_PUBLIC_ORIGIN` = that URL |
| Primary daemon | dobby, `https://dobby.tail0dd570.ts.net:9443` | env in `/etc/viberpit/daemon.env` + `daemon-endpoint.env` |
| Deploy controller, health timer | dobby | |
| Codex authority `viberpit-codex-auth` | dobby | user `ccswitch-auth`, state `/var/lib/ccswitch-codex-auth` |
| Postgres 16 | dobby, tailnet-only listener, `pg_hba` `/32` per runner | collation version warning (2.39 vs OS 2.43) |
| Account store `~/.claude-accounts` | dobby root NVMe, 1.8 GB | coherent SSHFS profile on runners |
| Shared `~/.claude` | dobby, 22 GB, a dotfiles git repo | cached SSHFS profile on runners |
| `/mnt/hdd-storage` | dobby HDD, 1.8 TB, 141 GB used | holds `ccswitch-archives`, `ccswitch-ca` backup, and unrelated personal data |
| mTLS CA (`ca3.key`) | dobby `/etc/viberpit/tls` | signs every runner cert and the edge client cert |
| thready | worker daemon + `viberpit-mounts` from dobby + daemon-ensure timer | ~30 `gha-s*` runner users |
| Display bridge | dobby `ACCEPT_FROM=rocky,thready`; thready has waypipe, xauth, libxcb 1.17, and dobby→thready SSH works | rocky→dobby already in use |

## Approaches considered

1. **Staged, one outage — chosen.** Display bridge first; build thready's primary side alongside
   the live system; one drained swap; archives decided separately. Smallest outage, rollback per
   stage, matches the 2026-09-07 cutover pattern the fleet has already run once.
2. **Everything in one window, archives included.** Less bookkeeping, but a longer outage and a
   single large rollback. Rejected by the owner in favour of 1.
3. **Edge only.** Rejected: unsafe for the reasons above.

## The stages

### Stage 1 — thready → dobby display (no outage)

Already mostly in place. Set Settings → Fleet → thready → Display to "dobby's desktop", confirm
the `→ dobby: bridge up` chip on the next GUI-needing session, and open a test window (`xeyes`,
`foot`) from a thready session. Rollback: set it back to "Local".

This stage is independent of the rest and stays correct after the swap: after Stage 3 the
*target* (dobby) is a worker, and the bridge is brokered by the edge (now on thready). The
builder must confirm the broker works when the edge's own host is a bridge **source** (today the
edge host has only ever been the target).

### Stage 2 — build thready's primary side (no outage)

Everything here is installed but **not started** (or started in a mode that serves no traffic),
so the live fleet is unaffected:

- **Postgres on thready — the `ccswitch` database only.** dobby's cluster also holds ~90 other
  databases (KinDash, MES, portfolio-advisor, reasonbridge and their test DBs), so it is **not**
  promoted or retired; only `ccswitch` (66 GB) moves. A dump/restore of 66 GB is too slow for the
  outage, so seed by **per-database logical replication** (PG16 publication on dobby,
  subscription on thready). Logical replication does not carry sequences: sync every sequence
  after writers stop, before thready takes a write. Tailnet-only listener and `pg_hba` `/32`
  entries for dobby, rocky and thready itself, as in the onboarding runbook. Resolve the
  collation-version warning on the new cluster rather than copying it. Moving the other
  databases off dobby is a non-goal here.
- **Edge, deploy controller, health timer** units installed on thready from the repo templates,
  with env files built from dobby's (secrets copied host-to-host, never printed or committed).
  `VIBERPIT_PUBLIC_ORIGIN` and `VIBERPIT_SESSIOND_ENDPOINT` point at thready. Same
  `VIBERPIT_MASTER_KEY` and session secret, so tokens and cookies stay valid.
- **Primary daemon env** prepared on thready (role primary, local account store, no mounts).
- **Codex authority** installed on thready (user, binary at the pinned version, unit) but
  **disabled** — it must never run beside dobby's (anti-goal). Per
  `docs/runbooks/codex-credential-authority.md`, including the real version/schema probe.
- **CA.** Copy `ca3.pem`/`ca3.key` to thready's `/etc/viberpit/tls` (root-only). Mint thready's
  edge client cert (CN=edge) signed by ca3, so runners keep trusting the edge without re-issuing
  their server certs. dobby's daemon needs a server cert valid for its worker endpoint (it has one).
- **Mounts on dobby.** Install `viberpit-mounts.service` and `bin-viberpit-mounts.sh` on dobby,
  configured to mount from thready, **not enabled**.
- **Resource priority on thready.** Give `viberpit.service`, `viberpit-daemon.service` and
  Postgres a higher `CPUWeight`/`IOWeight` than the `gha-s*` runner slices, so CI bursts cannot
  starve the edge. Exact values are the builder's call.
- **Rehearsal.** Start thready's edge against the replica (read-only) on a non-public port and
  confirm it boots, serves `web/dist` and passes its startup doctor. Stop it again.

Rollback: remove what was installed; nothing live changed.

### Stage 3 — the swap (the one outage)

Modelled on the 2026-09-07 canonical cutover in `docs/runbooks/viberpit-host-cutover.md`:

1. Announce the window; pause the deploy controller and watchdogs on all hosts; pause automations
   and the Backlog Runner so nothing dispatches mid-swap.
2. `begin_drain` on all three daemons; wait for `drain_status` ready (zero busy/condensing).
   `snapshot_deploy` on each and keep the snapshots privately.
3. Stop, in order: dobby edge, deploy controller, Codex authority, then all three daemons
   gracefully; unmount runners' SSHFS mounts.
4. Final data move, with every writer stopped:
   - Postgres: wait for zero subscription lag, sync sequences, drop the subscription; verify row
     counts/checksums on the hottest tables (as in `postgres-cutover.md` § verify).
   - `~/avd-golden` (3.2 GB, signed-in emulator goldens, in the default mount list of
     `deploy/bin-viberpit-mounts.sh`) moves with the canonical storage to thready.
   - `rsync -aHAX --numeric-ids` of `~/.claude-accounts` and `~/.claude` from dobby to thready,
     preserving the `~/.claude/CLAUDE.md` → `~/.claude-accounts/shared/CLAUDE.md` link and the
     `~/.claude` git repo. A pre-warm rsync in Stage 2 keeps this short.
   - Codex authority state `/var/lib/ccswitch-codex-auth`, same owner/mode.
5. Flip roles: thready daemon → primary (local store, `require-mounts` drop-in removed); dobby
   daemon → worker (env from the onboarding runbook, `require-mounts` added, mounts from thready
   enabled); rocky's and thready's mount sources and every `VIBERPIT_DB_URL` → thready.
   Update the fleet registry rows (`ssh_host`, endpoint, `repoPath`) via `PUT /api/fleet/hosts/…`.
6. Start, in order: thready Postgres (primary), Codex authority, primary daemon, edge, deploy
   controller; then dobby and rocky mounts and worker daemons. `restore_deploy` on each daemon and
   inspect every failed/replayed result; check `resume_recovery_status`.
7. Point the host-independent service name at thready's edge (see "Address change"). Leave
   dobby's `tailscale serve :8443` answering with a notice until Stage 5.
8. Verify (below), then restore watchdogs, automations and the Backlog Runner.

Rollback: up to step 6, stop thready's services and restart dobby's untouched originals (dobby's
data is still authoritative until thready accepts its first write). The go/no-go gate sits
immediately before step 6. *(Builder's call, recorded:)* after step 6, set up **reverse logical
replication** of `ccswitch` from thready back to dobby for the soak, so a rollback during the
soak loses no writes; the account store gets a nightly rsync back to a dated copy on dobby for
the same period. Both are removed in Stage 5.

*(Builder's call, recorded:)* the owner is present for the window (several checks need a phone
and dobby's desktop). If the drain is not ready within 30 minutes, abort before step 3 and
reschedule; never force-stop a turn to meet the window.

### Stage 4 — archives (decided separately)

`/mnt/hdd-storage/ccswitch-archives` stays on dobby's HDD until the owner decides. While it stays,
thready mounts it from dobby, so archiving and archive reads depend on dobby being up.
*(Builder's call, recorded:)* that is a **soft** dependency — thready's primary daemon keeps no
`Requires=` on the archive mount (only the account store is load-bearing, and it is local on
thready), so a dobby reboot degrades archiving rather than taking down the fleet. Options to
decide later: move the archives to thready's disk, keep them on dobby, or put them on other
storage. The `ccswitch-ca` backup on that disk should gain a copy on thready either way.

### Stage 5 — clean-up on dobby

After a soak period (builder proposes its length), disable and remove the primary-only units from
dobby (edge, deploy controller, health timer, Codex authority) and the reverse replication, then
drop dobby's copy of the `ccswitch` database after a dated `pg_dump` backup the owner approves
deleting. dobby's Postgres server itself stays for its other databases. Update the hardware-watchdog load thresholds,
which were tuned for a server, if they no longer suit a desktop.

## dobby's desktop Claude (owner decision, 2026-12-02)

The owner runs `claude` directly in dobby terminals, on the default `~/.claude`. **Decision:
dobby mounts `~/.claude` from thready like every runner; there is one shared copy.** Accepted
cost: terminal Claude on dobby is unavailable while thready or the mount is down.

Consequence the builder must handle: dobby's desktop is now a regular *writer* through the mount
(credentials, `.claude.json`-style atomic renames, transcripts), not only a reader. Today
`~/.claude` uses the **cached** SSHFS profile, which is the #1005 torn-read shape for files
rewritten by temp file + rename. On dobby, mount `~/.claude` with the **coherent** profile
(`VIBERPIT_MOUNT_COHERENT_PATHS`), and check whether rocky needs the same once dobby writes
through it. Verify with the § 6 torn-read counters after the swap. The `~/.claude` git repo
moves with the directory; commits are then made against thready's copy (through the mount or
over SSH).

## Verification

- Edge health, startup report and expected SHA at the new origin; the UI loads from a phone and
  from dobby's browser.
- One fresh Claude turn and one fresh Codex turn on each of thready, dobby and rocky.
- A reauth flow completes (runs on thready's Xvfb).
- Credential envelopes: runners receive a new generation from thready, and dobby no longer mints any.
- A display-needing session on thready and one on rocky both open on dobby's desktop.
- No torn-read alerts (`viberpit-health-check.sh` § 6) on dobby or rocky for a few hours.
- A deploy through the controller on thready rolls out to all three hosts.
- dobby's ViberPit memory/CPU footprint, before vs after, recorded in the receipt.

## Address change and clients

The UI URL changes from `dobby…:8443` to `thready…:8443`. Clients that hold the old URL: the
Android app, browser bookmarks and PWA installs, any claude.ai connector or MCP client pointed at
the edge, and `VIBERPIT_PUBLIC_ORIGIN`-derived links already sent (notifications, PR comments).
**Owner decision (2026-12-02): move to a host-independent tailnet name** (a Tailscale Service,
e.g. `https://viberpit.tail0dd570.ts.net`) that follows the primary, so this is the last time
clients are re-pointed. Consequences for the builder:

- Set up the service name in Stage 2 (Tailscale admin: tag thready and grant the access rule),
  served by thready, and test it against the rehearsal edge.
- `VIBERPIT_PUBLIC_ORIGIN` becomes the service URL. Check every place that derives an origin or
  allowlists a host from the machine name rather than this setting, e.g. the Tailscale-identity
  auth (`server/auth/identity.py`, which reads MagicDNS machine names), the #3605 public-origin
  port check, MCP OAuth redirect URIs (`server/mcp_health/one_tap.py`) and the Android app's
  configured origin. Any that assume origin host == a machine name is a code change in scope.
- Push subscriptions, PWA installs and MCP login callbacks re-register once against the new
  origin. List each in the cutover checklist, with the owner action needed.
- dobby's `tailscale serve :8443` is removed in Stage 5; old dobby links stop working then.

## Open questions

- (Owner, Stage 4) Where should the archives live long term?

## Left to the builder

Postgres seeding method (within the freshness anti-goal), exact resource weights, soak length,
per-step command scripts, the order of runbook updates, and receipts in the style of the
2026-09-07 cutover.
