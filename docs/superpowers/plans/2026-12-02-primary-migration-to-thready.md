# Move the ViberPit primary from dobby to thready — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development for
> **Part A** (repo tasks A1–A3). **Part B** (operator tasks B1–B5) touches live hosts and restarts
> daemons, which kills background subagents (memory: daemon restarts stop subagents), so Part B
> runs in the main session, one stage per owner approval, never delegated. Steps use checkbox
> (`- [ ]`) syntax for tracking.

**Goal:** thready becomes the fleet primary (edge, controller, primary daemon, `ccswitch` DB,
canonical account store and `~/.claude`, both credential authorities, CA); dobby becomes a
worker and the display target for rocky and thready.

**Architecture:** Repo work first (mount script that can take files from more than one source host,
resource-priority drop-ins, migration runbook and doc sweep), merged and deployed before any
host changes. Then five operator stages, matching the spec, each with its own rollback; only B3 stops
sessions.

**Tech Stack:** bash + systemd units (`deploy/`), pytest (`server/tests/test_mounts_unit.py`),
PostgreSQL 16 logical replication, rsync, Tailscale Services, the daemon drain/snapshot RPCs.

**Spec:** `docs/superpowers/specs/2026-12-02-primary-migration-to-thready-design.md`

## Global Constraints

- Hosts: dobby `100.102.11.121`, thready `100.65.135.111`, rocky `100.69.70.109`; tailnet
  `tail0dd570.ts.net`.
- Only the `ccswitch` database moves. dobby's Postgres cluster and its ~90 other databases stay.
- Never two live credential authorities: thready's `viberpit-codex-auth` stays disabled **and
  held** (hold drop-in `ConditionPathExists=/etc/viberpit/codex-auth.ACTIVE`; `systemctl mask`
  fails on a unit file in `/etc`) until B3 step 6; dobby's primary daemon is stopped before thready's starts.
- Never force-stop a turn. Drain not ready in 30 min → abort before stopping anything and reschedule.
- Secrets are copied host-to-host with `sudo install -m600`, never printed, logged or committed.
- New env keys use the `VIBERPIT_` prefix; no new `ccswitch`/`CCSWITCH_` spellings (brand ratchet).
- Commit messages and PR bodies go in files (`-F`/`--body-file`) — the Bash hook denies
  deploy-verb + prod-word command text.
- Every `systemctl restart|stop viberpit-daemon` waits for the drain; it blocks, expected.
- New UI origin: `https://viberpit.tail0dd570.ts.net` (Tailscale Service `svc:viberpit`).
- Archives (`/mnt/hdd-storage`) stay on dobby; every mount of them is **optional** (soft).

## Review Focus

1. **dobby reboots while it is the archive source** → rocky's and thready's mount units must still
   succeed and their daemons start; only archiving degrades. Pinned by A1
   `test_optional_path_failure_does_not_fail_the_unit`.
2. **Sequences not carried by logical replication** → the first insert on thready hits a duplicate
   key. Pinned by B3 step 4's sequence sync and its insert probe.
3. **Identity through the Tailscale Service proxy** → `/api/me` must still resolve the owner via
   the service URL, or every UI request 401s. Pinned by B2 step 9's rehearsal check.
4. **dobby's desktop writing `~/.claude` through a cached mount** → #1005 torn reads. Pinned by
   A1 `test_per_host_coherent_paths_override_applies_to_dot_claude` and B4's torn-read counter.
5. **CI load starves the edge on thready** (load avg ~160 on 128 cores, 2026-12-02). Pinned by
   A2 `test_primary_services_outweigh_user_slice` and B4's latency check.

---

## Part A — repo (one PR, subagent-driven)

URL audit (spec § Address change), done while planning: every origin derives from
`VIBERPIT_PUBLIC_ORIGIN` (`server/auth/origin.py`, `server/mcp_health/one_tap.py`,
`server/api/config.py`), and the Android app takes its server address from its Server picker. So the
new origin is configuration only, with no code task. `server/auth/identity.py:client_node_name`
compares the *browser's* machine with a session's host for display routing, and doesn't depend
on the edge host.

### Task A1: Mount script supports per-path sources and optional paths

**Files:**
- Modify: `deploy/bin-viberpit-mounts.sh` (source-host resolution, path loop, header comment)
- Modify: `deploy/viberpit-mounts.service` (Description/comments: "from the primary", not "from dobby")
- Test: `server/tests/test_mounts_unit.py`

**Interfaces:**
- Produces (env, read by B2/B3 drop-ins):
  - `VIBERPIT_MOUNT_SOURCE_HOST` — default source, `user@host`. Fallback chain, in order:
    `VIBERPIT_MOUNT_SOURCE_HOST`, `VIBERPIT_DOBBY_HOST`, `CCSWITCH_DOBBY_HOST`,
    `tony@100.102.11.121` (default **unchanged** until B5).
  - `VIBERPIT_MOUNT_PATH_SOURCES` — space-separated `path=user@host` overrides,
    e.g. `/mnt/hdd-storage=tony@100.102.11.121`.
  - `VIBERPIT_MOUNT_OPTIONAL_PATHS` — space-separated paths whose failure (after retries) is logged
    as `viberpit-mounts: optional path <p> not mounted` on stderr and does **not** set the exit code.
    Default empty.

- [ ] **Step 1: Write failing tests** (same stub-sshfs harness the file already uses):
  - `test_source_host_env_wins_over_legacy_dobby_host`: set both `VIBERPIT_MOUNT_SOURCE_HOST=a@x`
    and `VIBERPIT_DOBBY_HOST=b@y`; assert the stub saw `a@x:<path>` for every path.
  - `test_legacy_dobby_host_still_honoured`: only `VIBERPIT_DOBBY_HOST=b@y`; assert `b@y:`.
  - `test_per_path_source_override`: `VIBERPIT_MOUNT_PATH_SOURCES="<p2>=c@z"`; assert `<p2>` from
    `c@z`, the others from the default source.
  - `test_optional_path_failure_does_not_fail_the_unit`: stub fails `<p2>` on every attempt;
    `VIBERPIT_MOUNT_OPTIONAL_PATHS=<p2>`; assert exit 0, `<p1>` mounted, stderr contains
    `optional path <p2> not mounted`, attempts on `<p2>` == `VIBERPIT_MOUNT_ATTEMPTS`.
  - `test_required_path_failure_still_fails_the_unit`: same but not optional → exit non-zero.
  - `test_per_host_coherent_paths_override_applies_to_dot_claude`:
    `VIBERPIT_MOUNT_COHERENT_PATHS="<accounts> <dotclaude>"`; assert both got `attr_timeout=0`.
- [ ] **Step 2: Run** `pytest server/tests/test_mounts_unit.py -v` → the six new tests FAIL.
- [ ] **Step 3: Implement** in `bin-viberpit-mounts.sh`: `source_for <path>` (override map, else
  default) beside `opts_for`; `is_optional <path>`; the loop uses both. Rename `DOBBY` → `SOURCE`.
  Header comment: "the primary is canonical", keep the incident history.
- [ ] **Step 4: Run** `pytest server/tests/test_mounts_unit.py -v` → all PASS (old ones included).
- [ ] **Step 5: Commit** `feat(mounts): per-path sources and optional paths for a movable primary`.

### Task A2: Resource priority for primary services

**Files:**
- Create: `deploy/viberpit.service.d/priority.conf` — `[Service] CPUWeight=1000` `IOWeight=1000`
- Create: `deploy/viberpit-daemon.service.d/priority.conf` — `CPUWeight=200` `IOWeight=200`
  (sessions run pytest/builds inside the daemon cgroup; a higher weight would starve CI outright)
- Create: `deploy/viberpit-codex-auth.service.d/priority.conf` — `CPUWeight=1000` `IOWeight=1000`
- Modify: `deploy/README.md` — a "Resource priority on a shared server" subsection: what the
  weights do (cgroup v2 siblings in `system.slice`; CI slots live in `user.slice`), and the
  host-local Postgres drop-in `/etc/systemd/system/postgresql@16-main.service.d/priority.conf`
  with `CPUWeight=1000` `IOWeight=1000` (not repo-owned: Postgres is a distro unit).
- Test: `server/tests/test_mounts_unit.py` (it already parses units with real systemd)

- [ ] **Step 1: Write failing test** `test_primary_services_outweigh_user_slice`: parse the three
  drop-ins; assert edge and codex-auth `CPUWeight == 1000` and `IOWeight == 1000`, daemon
  `== 200`; and that `test_canonical_templates_pass_real_systemd_parser` accepts them (extend its
  parametrization to include the drop-in directory if it doesn't already).
- [ ] **Step 2: Run** it → FAIL (files missing).
- [ ] **Step 3: Create** the three drop-ins with a one-line comment naming the spec.
- [ ] **Step 4: Run** `pytest server/tests/test_mounts_unit.py -v` → PASS.
- [ ] **Step 5: Commit** `feat(deploy): CPU/IO weight drop-ins so CI load cannot starve the edge`.

### Task A3: Migration runbook and "dobby is the primary" doc sweep

**Files:**
- Create: `docs/runbooks/primary-host-migration.md` — host-neutral ("old primary" / "new
  primary"), the B1–B5 checklists below as the procedure, with a "Receipt" section left for B4.
- Modify (present-tense claims only; dated incident notes stay as written):
  `deploy/README.md` (§ Remote mounts "dobby is canonical", § Runtime env "as on dobby"),
  `docs/runbooks/onboarding-a-session-runner.md` (Step 1 "Postgres (on dobby)", Step 3 "On dobby
  (has ca3…)", the env template comment), `docs/runbooks/display-bridge.md` ("on dobby (the usual
  target)" stays true — leave; fix only edge-host claims), docstrings in `server/app.py`
  `_build_reauth_facade`, `server/sessions/claude_authority.py`,
  `src/viberpit/credential_envelope.py`, `server/localstate.py`,
  `server/sessions/scratch_config.py` → "the primary".
- Do NOT touch `.agents/instructions/core.md` (at its render cap).

- [ ] **Step 1: Write** the runbook and edits.
- [ ] **Step 2: Run** `ruff check src/ server/` and
  `pytest server/tests/test_brand_ratchet.py -q` → clean / PASS.
- [ ] **Step 3: Commit** `docs: host-neutral primary migration runbook; stop naming dobby as primary`.

**Part A gate:** all four `lint-and-test` steps plus `npm`-free (no web changes); PR ready +
`gh pr merge --squash --auto`; then deploy through the controller and confirm both daemons and the
edge report the SHA (`GET /api/deploy/status`). The new mount env is inert until a drop-in sets it.

---

## Part B — operator stages (main session, owner approval per stage)

**Authoritative procedure:** `docs/runbooks/primary-host-migration.md` (Task A3). Where it differs
from the steps below, the runbook wins. It adds four things this plan missed:
- the Codex authority needs its own server cert for the new primary, plus copies of its CA dir,
  `codex-auth.env` and the `codex-edge` identity;
- the fleet CA copy also covers `ca3.srl`, `ca.pem` and `ca-bundle.pem`;
- thready's Postgres is set to `wal_level=logical` at install, so the reverse replication needs
  no later restart;
- a rollback during the soak re-syncs dobby's sequences.

Every B task starts with: `AskUserQuestion` "Run stage Bn now?"; on no, stop. Logs tee to
`/tmp/primary-migration-Bn.log`. Sanitized receipts go to `~/.local/state/viberpit-cutover/` on the
host they concern.

### Task B1: thready → dobby display (no outage)

- [ ] Settings → Fleet → thready → Display = "dobby's desktop".
- [ ] Start a thready session that runs `xeyes`; expected: window on dobby, chip
  `→ dobby: bridge up`. Fallback reason recorded? → follow `display-bridge.md` § 5.
- [ ] Rollback: set Display back to "Local".

### Task B2: Build thready's primary side (no outage)

Nothing here serves traffic or mints credentials.

- [ ] 1. **Postgres 16 on thready**: install `postgresql-16`, tailnet-only `listen_addresses`,
  `pg_hba` `/32` for dobby, rocky, thready (`ccswitch` role, scram), host-local priority drop-in
  (A2). Create role `ccswitch` and empty DB `ccswitch` with dobby's locale/encoding; load schema
  with `pg_dump --schema-only` from dobby.
- [ ] 2. **Logical replication**: on dobby set `wal_level=logical` (needs a Postgres restart —
  schedule it when nothing is mid-turn; it blips every daemon's DB pool); `CREATE PUBLICATION
  viberpit_move FOR ALL TABLES` in `ccswitch`; on thready `CREATE SUBSCRIPTION viberpit_move ...`.
  Expected: `pg_stat_subscription` streaming; initial copy of 66 GB completes; lag < 5 s steady.
- [ ] 3. **Runtime**: thready's checkout at the deployed SHA, venv, `web/dist` built. Install
  `viberpit.service`, `viberpit-deploy-controller.service`, `viberpit-health.timer` and the local
  `viberpit-daemon.service` template **not enabled**; keep the remote daemon unit running.
- [ ] 4. **Env**: build thready's `viberpit.env`, `daemon.env`, `daemon-endpoint.env` from dobby's
  (copied root-to-root, `0600`), changing only: `VIBERPIT_DB_URL` → thready local,
  `VIBERPIT_PUBLIC_ORIGIN=https://viberpit.tail0dd570.ts.net`,
  `VIBERPIT_SESSIOND_ENDPOINT=https://thready.tail0dd570.ts.net:9443`, role primary.
  Same `VIBERPIT_MASTER_KEY` and session secret.
- [ ] 5. **Codex authority**: per `codex-credential-authority.md` — `ccswitch-auth` user, pinned
  binary, real version/schema probe passes; unit installed then
  held per the runbook § "Holding the Codex authority" (hold drop-in, no marker, `disable --now`).
  Expected: the runbook's hold check passes without starting anything (drop-in in `DropInPaths`,
  condition line in `systemctl cat`, no marker, `disabled`, `inactive`).
- [ ] 6. **CA**: copy `ca3.pem`/`ca3.key` to thready `/etc/viberpit/tls` (root, `0600` key); mint
  thready's server cert for `thready.tail0dd570.ts.net` and edge client cert (CN=edge) with
  onboarding Option A; verify against ca3 with the runbook's strict check. Copy
  `/mnt/hdd-storage/ccswitch-ca` to thready `/var/lib/viberpit/ca-backup` (root `0700`).
- [ ] 7. **Mount drop-ins staged, not applied**: write (not reload) the B3 drop-ins under
  `/root/primary-migration/dropins/<host>/` for rocky, dobby and thready (contents in B3 step 5).
- [ ] 8. **Pre-warm rsync** of `~/.claude-accounts`, `~/.claude`, `~/avd-golden` and
  `/var/lib/ccswitch-codex-auth` to thready (`rsync -aHAX --numeric-ids --delete`), as staging
  copies under `/home/tony/.primary-migration-staging/` — never onto live paths yet (thready's
  live paths are SSHFS mounts until B3).
- [ ] 9. **Tailscale Service + rehearsal**: admin console — define `svc:viberpit`, tag thready,
  grant the owner. Start thready's edge on `:8788` against an **empty scratch DB**
  `ccswitch_rehearsal` (never the subscriber `ccswitch`: the edge writes at startup, and the
  subscriber's fleet rows would let it reach the live daemons), with
  `VIBERPIT_ASSISTANT_ENABLED=false` and automations/Backlog Runner off. Serve it via
  `tailscale serve --service=svc:viberpit --https=443 http://127.0.0.1:8788`. Expected from the
  owner's phone: UI loads at `https://viberpit.tail0dd570.ts.net`, `GET /api/me` returns the owner
  login (Review Focus 3). Then stop the edge and the service serve, and drop `ccswitch_rehearsal`.
- [ ] Rollback: `systemctl disable` everything installed, drop subscription/publication, remove
  staging copies. Nothing live changed.

### Task B3: The swap (the one outage, owner present)

- [ ] 1. Pause: deploy controller, `viberpit-health.timer` (dobby), `viberpit-daemon-ensure.timer`
  (rocky, thready), Backlog Runner and automations (UI kill switches).
- [ ] 2. `begin_drain` on all three daemons; poll `drain_status` until ready, zero busy/condensing.
  30-min cap → abort (undo step 1). Then `snapshot_deploy` on each; store under `/root/primary-migration/`.
- [ ] 3. Stop on dobby: `viberpit`, `viberpit-deploy-controller`, `viberpit-codex-auth`,
  `viberpit-daemon`; stop rocky's and thready's daemons; stop `viberpit-mounts` on rocky and thready.
- [ ] 4. **Data**: Postgres — wait `pg_stat_subscription` lag 0; `ALTER SUBSCRIPTION ... DISABLE`;
  copy every sequence's `last_value` dobby → thready (`setval`); `DROP SUBSCRIPTION`. Verify row
  counts of `sessions`, `session_events`, `ci_test_result` match; probe: insert + delete one row in
  `sessions` on thready succeeds (Review Focus 2). Files — final `rsync -aHAX --numeric-ids --delete`
  dobby → thready live paths for `~/.claude-accounts`, `~/.claude`, `~/avd-golden`,
  `/var/lib/ccswitch-codex-auth`; check `~/.claude/CLAUDE.md` is still the symlink into the store.
- [ ] **GO/NO-GO** (owner): counts match, probe passed, rsync exit 0. NO-GO → start dobby's
  original units, re-enable timers; done.
- [ ] 5. **Roles + mounts** (install the staged drop-ins, `daemon-reload`):
  - thready: daemon unit → local template, env role primary; remove `require-mounts.conf`;
    `viberpit-mounts` drop-in `VIBERPIT_MOUNT_PATHS=/mnt/hdd-storage`,
    `VIBERPIT_MOUNT_SOURCE_HOST=tony@100.102.11.121`,
    `VIBERPIT_MOUNT_OPTIONAL_PATHS=/mnt/hdd-storage`.
  - dobby: daemon unit → remote template, env role worker + `VIBERPIT_DB_URL` → thready; install
    `viberpit-mounts` + `require-mounts.conf`; drop-in `VIBERPIT_MOUNT_SOURCE_HOST=tony@100.65.135.111`,
    `VIBERPIT_MOUNT_PATHS="/home/tony/.claude-accounts /home/tony/.claude /home/tony/avd-golden"`,
    `VIBERPIT_MOUNT_COHERENT_PATHS="/home/tony/.claude-accounts /home/tony/.claude"`. Move dobby's
    local `~/.claude-accounts`, `~/.claude`, `~/avd-golden` aside to `*.pre-thready-20261202`
    (not deleted) so the mountpoints are empty.
  - rocky: drop-in `VIBERPIT_MOUNT_SOURCE_HOST=tony@100.65.135.111`,
    `VIBERPIT_MOUNT_PATH_SOURCES=/mnt/hdd-storage=tony@100.102.11.121`,
    `VIBERPIT_MOUNT_OPTIONAL_PATHS=/mnt/hdd-storage`; `VIBERPIT_DB_URL` → thready.
  - Codex runner/edge env on every host → thready authority endpoint.
- [ ] 6. **Start**: thready: release `viberpit-codex-auth` (marker + `enable --now`), then daemon, edge,
  controller; dobby mounts + daemon; rocky mounts + daemon; thready archive mount. Fleet registry:
  `PUT /api/fleet/hosts/<host>` for endpoint/`ssh_host`/`repoPath` changes. `restore_deploy` on
  each daemon; inspect every failed/replayed result; `resume_recovery_status`.
- [ ] 7. Point `svc:viberpit` at thready's `:8787`; dobby's `tailscale serve :8443` → a static
  "moved to viberpit.tail0dd570.ts.net" page.
- [ ] 8. Reverse replication for the soak: publication on thready, subscription on dobby's
  `ccswitch` (dobby's copy, truncated first, is now the standby). Nightly rsync thready → dobby
  `*.pre-thready-…` copies via a root timer.
- [ ] 9. Re-enable timers, automations, Backlog Runner.
- [ ] Rollback after step 6: stop thready primaries; let reverse replication catch dobby up; undo
  step 5 drop-ins; move dobby's `*.pre-thready-*` back; start dobby's originals.

### Task B4: Verify and soak (7 days)

- [ ] Spec § Verification, every line, recorded in the runbook's Receipt: health + SHA at the new
  origin; one Claude and one Codex turn per host; reauth on thready; runners get a new envelope
  generation and dobby mints none (`journalctl` on dobby shows no envelope mint after the swap);
  display windows from thready and rocky land on dobby; `viberpit-health-check.sh` § 6 torn-read
  counters 0 on dobby and rocky for 4 h (Review Focus 4); a controller deploy reaches all three hosts.
  If rocky's counter is non-zero (dobby's desktop now rewrites files under `~/.claude`), add
  `/home/tony/.claude` to rocky's `VIBERPIT_MOUNT_COHERENT_PATHS` and remount when idle.
- [ ] Edge p95 for `GET /api/sessions` under CI load < 500 ms (Review Focus 5); if not, raise
  weights before the soak ends.
- [ ] Clients: owner re-points the Android app (Server picker), PWA, bookmarks (owner's Chrome
  "ViberPit" folder), re-registers push and each MCP one-tap connector.
- [ ] Record dobby's ViberPit RSS/CPU before vs after.

### Task B5: Clean-up on dobby (after the soak, owner approval)

- [ ] Drop reverse subscription; `pg_dump -Fc ccswitch` from dobby to
  `/mnt/hdd-storage/session-backups/ccswitch-pre-thready-<date>.dump`; owner approves → `DROP
  DATABASE ccswitch` on dobby. dobby's Postgres server stays.
- [ ] Disable + remove dobby's edge, controller, health timer, codex-auth units, the nightly rsync
  timer, `tailscale serve :8443`; dated `*.pre-thready-*` copies deleted only with owner approval.
- [ ] Repo PR: flip the A1 default source to `tony@100.65.135.111`; update `deploy/viberpit-mounts.service`
  comments.
- [ ] Revisit `/etc/watchdog.conf` load thresholds on dobby (desktop) and install them on thready.
- [ ] Update memories that name dobby as the edge (e.g. `reaching-the-edge-from-rocky`,
  `dobby-port-443-is-not-the-viberpit-edge`).
- [ ] Stage 4 (archives) stays open: hand back to the owner for the decision.
