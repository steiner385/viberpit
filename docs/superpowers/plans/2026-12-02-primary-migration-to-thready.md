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
  fails on a unit file in `/etc`) until runbook stage 3 step 6; dobby's primary daemon is stopped before thready's starts.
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
   key. Pinned by runbook stage 3 step 4 (sequence sync and the `ci_test_result` insert probe).
3. **Identity through the Tailscale Service proxy** → `/api/me` must still resolve the owner via
   the service URL, or every UI request 401s. Pinned by runbook stage 2 step 9 (rehearsal `GET /api/me`).
4. **dobby's desktop writing `~/.claude` through a cached mount** → #1005 torn reads. Pinned by
   A1 `test_per_host_coherent_paths_override_applies_to_dot_claude` and runbook stage 4's torn-read counter line.
5. **CI load starves the edge on thready** (load avg ~160 on 128 cores, 2026-12-02). Pinned by
   A2 `test_primary_services_outweigh_user_slice` and runbook stage 4's edge p95 line.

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
edge report the SHA (`GET /api/deploy/status`). The new mount env is inert until a drop-in sets it
**and** the host's installed copy `/home/tony/bin-viberpit-mounts.sh` is reinstalled from the
checkout (deploys never refresh it; an old copy ignores the new variables) — runbook stage 2 step 7.

---

## Part B — operator stages (main session, owner approval per stage)

**The procedure is `docs/runbooks/primary-host-migration.md` (Task A3); this plan does not repeat
it.** Each B task below is an owner-approval gate, a pointer to the runbook stage that is the
procedure, and only the plan-level notes the runbook does not carry. Stage mapping: runbook
§ "Stage map".

Every B task starts with: `AskUserQuestion` "Run stage Bn now?"; on no, stop. Logs tee to
`/tmp/primary-migration-Bn.log`. Sanitized receipts go to `~/.local/state/viberpit-cutover/` on the
host they concern.

### Task B1: thready → dobby display (no outage)

- [ ] Gate: owner approves B1.
- [ ] Procedure: runbook § "Stage 1 — new primary → display target".

### Task B2: Build thready's primary side (no outage)

- [ ] Gate: owner approves B2. Precondition: Part A merged and deployed to every host.
- [ ] Procedure: runbook § "Stage 2 — build the new primary's side", steps 0–9, with § "Staging
  and installing host files" (nothing installed over a live path) and § "Holding the Codex
  authority".
- [ ] Plan note: the step 9 rehearsal is the Review Focus 3 check (`GET /api/me` through the
  service name).

### Task B3: The swap (the one outage, owner present)

- [ ] Gate: owner approves B3 and is present for the window (phone and dobby's desktop checks).
- [ ] Procedure: runbook § "Stage 3 — the swap", including its GO / NO-GO gate, the step 5
  partial-failure undo and "Rollback after step 6".

### Task B4: Verify and soak (7 days)

- [ ] Gate: owner approves B4.
- [ ] Procedure: runbook § "Stage 4 — verify and soak", every line recorded in its Receipt.
- [ ] Plan note, owner actions the runbook only lists: re-point the Android app (Server picker),
  the PWA and the bookmarks (owner's Chrome "ViberPit" folder) to
  `https://viberpit.tail0dd570.ts.net`; re-register push; sign each MCP one-tap connector in again.

### Task B5: Clean-up on dobby (after the soak, owner approval)

- [ ] Gate: owner approves B5 after the soak.
- [ ] Procedure: runbook § "Stage 5 — clean-up on the old primary".
- [ ] Plan notes:
  - Repo PR: flip the A1 default source in `deploy/bin-viberpit-mounts.sh` to
    `tony@100.65.135.111` and update `deploy/viberpit-mounts.service` comments; after it deploys,
    re-run the mount-script `install` on every host (runbook stage 2 step 7: deploys do not
    refresh the installed copy).
  - Update memories that name dobby as the edge (e.g. `reaching-the-edge-from-rocky`,
    `dobby-port-443-is-not-the-viberpit-edge`).
  - Spec Stage 4 (archives) stays open: hand back to the owner for the decision.
