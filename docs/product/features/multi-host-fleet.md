---
slug: multi-host-fleet
parent: fleet-and-delivery-operations
title: Multi-Host Session Fleet
state: live
links:
  code:
    - server/sessions/fleet.py
    - server/sessions/fleet_orchestrator.py
    - server/sessions/primary_lease.py
    - server/sessions/host_upgrade.py
    - server/sessions/host_probe.py
    - server/api/fleet.py
    - server/ipc/orchestrator_rpc.py
    - server/sessions/session_move.py
    - src/viberpit/worktree_transfer.py
  prs: [720, 721, 807, 856, 884, 896, 900, 844]
---

# Multi-Host Session Fleet

Distribute sessions across healthy hosts while keeping each session’s ownership and fleet-wide coordination unambiguous.

**Problem** — a single host can only run so many live `claude` sessions, and it's a single point of
failure. Running the session daemon across several hosts (a "fleet" — e.g. `thready` as edge/primary
since 2026-12-03, plus `rocky` and `dobby` as session runners) needs new sessions steered to a host with headroom, each session's
owning host recorded so recovery/rotation don't fight across daemons, exactly one host driving
fleet-global automation, and stale cross-host bookkeeping cleaned up — without a two-primary
split-brain silently double-driving everything.

**Target users** — the operator who has added more than one host to their ViberPit deployment and
wants sessions spread across them, plus the dashboard that must show every host's health and every
fleet session in one view.

**Desired outcome** — new sessions are dispatched to the best-scoring healthy host and stamped with
that host permanently; each daemon owns only its own sessions for recovery/rotation; exactly one
primary holds a DB lease and runs the global automation loops; the primary's mirror of a worker's
sessions is evicted when the underlying row is deleted or archived elsewhere; hosts can be probed
for health/capacity and upgraded to a new commit from the app.

**Success metrics** — a session's `host` is stamped at creation and never re-inferred; dispatch
skips hosts marked unhealthy by the probe loop; at most one live `primary` lease exists (a fresh
foreign lease makes a second primary refuse to boot loudly); stale fleet-mirror ghosts are evicted
within two reconcile passes so automation inserts stop failing the session foreign key; a per-host
upgrade lands the target SHA and the daemon's `/info` confirms it.

**Non-goals** — automatic horizontal autoscaling or provisioning of new hosts (hosts are registered
by hand); cross-host live migration of a running session (only an idle session moves, by hand; see "Moving a session");
sharding fleet-global automation across hosts (it is deliberately single-primary); token refresh on
workers (the primary is the sole refresher to avoid racing shared token files).

**Notes** —
- **Host-partitioned ownership**: `Session.host` is stamped at creation by
  `FleetOrchestrator.create_session` (`server/sessions/fleet_orchestrator.py`), which tries hosts in
  ranked order and records the winner. It is a fact about the session, never re-inferred at read
  time. The orchestrator's `_owns_record` gates recovery/rotation: a worker owns only rows stamped
  with its own host; the primary owns unstamped legacy rows, its own, the UDS default, and orphaned
  rows whose stamp has left the registry (PR #856).
- **A preferred host fails over; a pinned host refuses**: `POST /api/sessions` `host` is a
  preference (`FleetRouter.pick(prefer=)` moves it first and keeps the rest as failover).
  `hostStrict: true` makes it a pin (`pick(strict=True)` → `[host]` or a refusal): an unknown host
  is the `unknown_host` 400, a disabled / unhealthy / full / engine-incompatible one the
  `pinned_host_unavailable` 409 with `reason` and `validHosts`. A pinned create never cascades to
  another host and is **never queued** — the queue has no host affinity (a host with room adopts
  any entry, below), so a queued pin would start wherever a slot opened first. The assistant's
  `create_session` tool sends every `host` it is given as a pin.
- **A full fleet queues, it never refuses**: when every enabled, healthy host is at its
  `max_sessions`, `FleetRouter.pick` still raises `NoHostAvailable` (the split-brain guard — the
  edge never runs a session in-process), but `FleetOrchestrator.create_session` turns a
  capacity-only refusal into a `queue_only` create on the first reachable daemon (primary first),
  which persists the session as `queued` exactly like the fleet-wide cap does. The API answers
  201 with `status: "queued"` and `queuePosition`, never the `no_host_available` 409 — that 409 is
  reserved for a fleet with no daemon reachable at all, and `no_engine_host_available` for an
  engine no runner can run. The drain (`_maybe_start_queued`) then respects host capacity: a daemon
  never starts a queued session past its own `max_sessions`, and a daemon with headroom ADOPTS an
  entry whose stamped owner is known full / down / disabled — taking the session lease first (#1379)
  and re-stamping the row with a compare-and-set, so the owner's own drain is refused rather than
  racing it (`SessionLeaseHeld` mid-spawn = skip, never end). The edge's `queue_drain_loop` (probe
  cadence, 30 s) nudges every host with headroom whenever the queue is non-empty, so "a slot freed
  on any host" always reaches the queue even when that host's event-driven drain already ran. The
  primary's `_resync_moved_queued_mirrors` re-reads the row of a driverless `queued` record whose
  host moved, so an adopted session's stale mirror becomes an ordinary foreign mirror rather than
  a zombie card.
- **Host scoring / visibility** (`server/sessions/fleet.py`, `server/sessions/host_probe.py`,
  `server/api/fleet.py`): `probe_loop` (~30s) writes each enabled host's health, SHA, protocol
  version, load, free memory, and active-session count into the registry; failure is recorded
  explicitly (`healthy=False`) rather than left stale. `score_host`/`rank_hosts` weight headroom,
  memory, and load: headroom is the free-slot *count* (saturating at 6), not the free fraction,
  and load is `loadAvg ÷ cpuCount` (raw load for a runner that predates `cpuCount`), so a
  128-core host running CI is neither penalised for its big cap nor scored as saturated. A
  protocol-version mismatch marks a host unhealthy so the edge never
  dispatches into an incompatible daemon. Host registry + health probing + Add Host UI shipped in
  PRs #720/#721; multi-host runner dispatch + onboarding in PR #807.
- **Single-primary lease** (`server/sessions/primary_lease.py`): a single `daemon_leases` row
  (`name='primary'`) makes "exactly one primary" a checked invariant. `acquire()` wins when the row
  is absent, held by the same host (crash-restart re-acquires instantly), or held by a host whose
  heartbeat went stale (fenced takeover); a live foreign lease makes the caller refuse to boot.
  `renew()` is the heartbeat (a failed renew is the runtime split-brain signal); `release()` hands
  the lease back on clean shutdown. TTL default 300s. Introduced with PR #856; the watchdog +
  split-brain guard were made fleet-aware in PR #844.
- **Fleet-mirror eviction**: the primary holds a `_records` mirror of every fleet session for the
  dashboard and global automation. When a session is deleted/archived on its owning worker host, the
  primary's mirror goes stale and drives autopilot to propose against a vanished row (every
  automation insert then fails the session foreign key until restart). `_reconcile_mirror_once`
  evicts foreign records whose DB row has vanished or gone inactive, two-strike so a mid-creation
  worker session is never dropped (PRs #896, #900).
- **Per-host daemon upgrade** (`server/sessions/host_upgrade.py`, `POST
  /api/fleet/hosts/{name}/upgrade`, PR #884): deploys only touch the edge, so a remote runner's
  checkout goes stale (rocky sat on a two-day-old SHA). This runs fetch → ff-only merge → editable
  pip → `sync` → `sudo -n systemctl restart` over SSH per registry host on demand, then verifies the
  daemon's `/info` reports the target SHA. Progress is polled via `GET /api/fleet/hosts`.
- **Worker-role separation**: `VIBERPIT_DAEMON_ROLE` selects `primary` (all background loops:
  poller, rotation monitor, autopilot, deploy watcher, lease heartbeat) vs `worker` (serves
  dispatched sessions only, never refreshes tokens). See KNOWN GAPS.
- **Moving a session** (D-17; `server/sessions/session_move.py`, `src/viberpit/worktree_transfer.py`):
  "Move to host…" in a session's menu resumes an idle **Claude** or **Codex** session on another
  fleet host, keeping its id, conversation and worktree path. It is manual and per session: no
  automatic rebalancing, no cloud. Where the move is refused, the dialog says why.
  - **What can move:** an idle session (no turn running, nothing queued, no open question,
    permission or plan card) that is not steering, or steered by, a live child or parent session.
    Live background tasks need a "Stop these tasks and move" confirm; the target re-arms them.
  - **How:** the edge claims the session (`sessions.moving_to`), the source pushes the branch and
    closes its driver, the row is restamped to the target, the target fetches, recreates the
    worktree at the same path, checks the transcript (size and last entry against the source's
    manifest, so a stale sshfs view is refused) and resumes. The source worktree is removed only
    after the target's driver has started and a recovery snapshot ref exists. Any failure after the
    export restores the session on the source. While it runs the card shows "Moving to <host>…"
    and sends are held (the draft is kept; a held "interrupt and post" retries as one). If the app
    cannot tell how a move ended, the dialog says "outcome unknown"; check the session's host in a
    minute.
  - **Codex** (#3347; `server/codex/thread_move.py`): a Codex thread lives in a host-local
    `CODEX_HOME`, so no shared tree holds it and the move copies it. After closing the driver, the
    source exports the thread's rollout file plus ViberPit's two per-thread sidecars (item times,
    turn history) inline in the move manifest over the daemon RPC (base64, capped at 128 MB raw;
    over the cap the move is refused with `MOVE_HISTORY_TOO_LARGE` before anything is touched).
    The target writes it under its own `CODEX_HOME` for the same account at the same relative
    path, verifies size and sha256, then resumes by thread id; a thread already present on the
    target refuses (`MOVE_HISTORY_EXISTS`, session restored to the source). At finalize the source
    renames its rollout to `….jsonl.moved-to-<host>`, so it cannot be resumed there while the
    bytes are kept. The stored manifest keeps only the descriptor (path, size, sha256), never the
    bytes.
  - **Stopping a turn:** Stop and stopping a subagent are refused only while a move is actually
    running. A claim that is merely held (a failed move awaiting the reconcile, or one stuck on a
    removed host) does not block them, so a turn an automation starts meanwhile can still be
    stopped.
  - **Recovery:** a claim left by a crash is reconciled on its own, at once after an edge restart
    and otherwise after 10 minutes. The target is trusted only once it has written its
    import-complete marker; holding the lease alone is not enough. One WARNING is logged per stuck
    episode.
  - **Privacy:** on a **private** repo, uncommitted changes are pushed to GitHub as a WIP commit
    under a hidden ref and the ref is deleted afterwards, but the commit stays fetchable by its
    SHA until GitHub garbage-collects it. You must tick a consent box naming the files. A **public**
    repo (or one whose visibility cannot be determined) must be clean: a dirty tree is refused,
    because a pushed commit would be readable by anyone with its SHA.
  - **API / switch:** `POST /api/sessions/{id}/move` and `GET /api/sessions/{id}/move/preflight`,
    both human-only; kill switch `VIBERPIT_SESSION_MOVE_ENABLED` (default on).
  - **Not built:** a "Drain host" action, a UI to clear a claim stuck on a host removed from
    the fleet for good (manual DB clear for now), and a check of org rulesets on private repos
    (`cairnea/KinDash`).
- **Dead-host adoption** (spec 002 Phase 4, #949; `server/sessions/adoption.py`): when a host
  stops heartbeating for `VIBERPIT_HOST_DEAD_AFTER_S` (default 300 s, measured on the DB clock)
  and still owns non-terminal sessions, the **primary** — and only while it holds a fresh primary
  lease and its own heartbeat is registered — fences that host first (`host_heartbeat.declare_dead`,
  a compare-and-swap with exactly one winner; a host that beat again meanwhile is never fenced) and
  then, per session: records `interrupted{host_lost, fromStatus}`, applies the same idle
  normalization a daemon restart does, and restamps `sessions.host` to the best healthy host by
  the fleet's ranked-host logic (a host with a stale heartbeat of its own is never a target), with
  `adopted_from` as the hand-over marker. Every daemon's always-on tick then **takes** the rows
  stamped for it: a session that was mid-turn or waiting on a human is resumed from its transcript
  (the per-account config dir is one shared tree across hosts — `specs/002-session-continuity/
  research.md`) and nudged, or, with no transcript reachable (a Codex thread stays in the dead host's
  `CODEX_HOME`), started fresh with a continuity prompt naming the lost host, repo, branch, goal and
  last prompt; a resting session is left to resume on its next prompt; a host at capacity queues it
  (`session_queue` entry with `adopted_resume`) and its drain resumes it when a slot frees. Each
  outcome records one `moved_host{from, to, reason, resume}` event. The fenced host, when it
  returns, has its next beat refused and **stands down** (`_on_fenced`, FR-202): drivers closed as
  a restart, leases released, nothing persisted, re-registered at the new fence, rehydrated to only
  what is still stamped to it — no session is ever driven by two hosts. Drill:
  `scripts/verify-cross-host-resume.sh` (manual, real binary).

**Known gaps (open issues)** —
- **#840 — worker role incomplete.** `orchestrator.start()` still launches all fleet-global
  automation loops on every daemon regardless of role, which blocks a clean worker/primary split.
  OPEN.
- **#816 — crash-loop escalation gap.** A crash-looping remote daemon escalates to nobody:
  `Restart=always` spins, the watchdog defers, and production stays down with no alert. OPEN.
- **#831 — edge polling load.** The edge polls the rocky daemon ~40 req/min across 8+ RPC methods;
  it should consolidate onto the events WS or back off. OPEN.

**Evidence** —
- `server/sessions/fleet_orchestrator.py` — ranked dispatch + host stamping (`create_session`, `_stamp_host`).
- `server/sessions/fleet.py` — `score_host`/`rank_hosts` capacity-aware scoring.
- `server/sessions/primary_lease.py` — `daemon_leases` acquire/renew/release, fenced takeover.
- `server/sessions/host_probe.py` — `probe_loop` health/capacity registry writes.
- `server/sessions/host_upgrade.py` + `server/api/fleet.py` — per-host SSH daemon upgrade endpoint.
- `server/ipc/orchestrator_rpc.py` — cross-host RPC surface.
- PRs: #720/#721 (host registry + Add Host UI), #807 (runner dispatch + onboarding), #856 (host
  partitioning + single-primary lease), #884 (per-host upgrade), #896/#900 (mirror eviction), #844
  (fleet-aware watchdog/split-brain guard).
- Open issues: #840 (worker role), #816 (crash-loop escalation), #831 (edge RPC polling).
