# Rocky session-host runbook

Operational reference for the cross-host session fleet: the **primary** (edge + database +
credentials; `thready` since 2026-12-03, `dobby` before) and the workers `rocky` and `dobby` (session
daemons). This document describes what was
**actually built** during the 2026-08-20 cutover (sub-project 2 of
`docs/superpowers/specs/2026-08-20-multi-host-session-fleet-design.md`), which differs from that
design's original plan in one load-bearing way: **decision 7 was reversed mid-execution — rocky
joined the tailnet.** The original plan routed dobby↔rocky over the LAN with a narrow Postgres
`/32` rule; that was rejected because the PostgreSQL wire protocol is cleartext (`scram-sha-256`
protects the password, not the data), so every session transcript and prompt would have crossed the
LAN readable. See `.superpowers/sdd/2026-08-20-rocky-session-host/progress.md` for the full
decision record.

If you find a command below that doesn't match reality, the live hosts are the source of truth —
this doc, not the other way around.

> **Primary moved 2026-12-03.** The primary role (edge, Postgres, deploy controller, both credential
> authorities, the canonical stores, the fleet CA) moved from dobby to thready; see
> [primary-host-migration.md](primary-host-migration.md). dobby is now a worker that is still the
> **display target** and still hosts the archives (`/mnt/hdd-storage`). Commands below say "the
> primary" where they used to say dobby; rocky's own role is unchanged.

## 1. Architecture summary

| | primary — thready (since 2026-12-03) | rocky (worker) |
|---|---|---|
| Role | web edge, Postgres, canonical credentials, primary session daemon | session daemon — owns every live `claude` process it runs |
| Identity | tailnet `thready.tail0dd570.ts.net`, `100.65.135.111` (tagged `tag:viberpit-primary`; UI at `https://viberpit.tail0dd570.ts.net`) | tailnet `rocky.tail0dd570.ts.net`, `100.69.70.109` |
| `viberpit.service` (edge) | active | not installed |
| `viberpit-daemon.service` | active as **primary** (`VIBERPIT_DAEMON_ROLE` unset; primary-daemon model since the fleet cutover, #852) | active + enabled as **worker** |
| Postgres | tailnet address + loopback only — **no LAN listener** | client only (asyncpg over tailnet) |
| `~/.claude-accounts` (account store, credentials, ledger) | canonical; **the only host that refreshes a Claude OAuth token** (`viberpit.accounts.is_refresh_authority`, #2625 — `flock` does not cross the sshfs mount, so a worker never calls the token endpoint) | local directory materialized from the primary's `creds_sync` push (store view); sshfs only before the cutover (§4.0). A worker never refreshes a token; its ledger writes are journaled back to the primary |
| `~/.claude` (shared skills/commands/hooks/plugins/projects) | canonical | sshfs mount from the primary |

dobby (`100.102.11.121`) is a worker like rocky (it mounts the same stores from the primary) and is
additionally the display target and the archive host (`/mnt/hdd-storage`, mounted from dobby by the
other hosts).

```
                         tailnet (WireGuard)
                               │
  ┌──────────── primary: thready (100.65.135.111) ─────────────────┐
  │  viberpit.service (edge, :8787) ← svc:viberpit :443            │
  │    │ fleet endpoints, e.g. https://rocky.tail0dd570.ts.net:9443│
  │    │ client cert/key/CA in /etc/viberpit/tls/                  │
  │  Postgres :5432 — tailnet address + loopback, no LAN listener  │
  │    pg_hba: one scram-sha-256 /32 line per worker               │
  │  viberpit-daemon.service — primary (credential authority)      │
  │  ~/.claude-accounts, ~/.claude — canonical, exported via sshfs │
  └─────────────────────────────┬───────────────────────────────────┘
                                 │ mTLS (mutual, CERT_REQUIRED)
  ┌────────────── rocky (100.69.70.109 / rocky.tail0dd570.ts.net) ─┐
  │  viberpit-daemon.service — https://…:9443                     │
  │    claude PTYs, MCP fleet, Xvfb (browser reauth)               │
  │    Postgres client → the primary, over the tailnet             │
  │  ~/.claude-accounts  ← local dir, pushed store view (§4.0)     │
  │  ~/.claude           ← sshfs from the primary (skills/hooks…)  │
  │  /mnt/hdd-storage    ← sshfs from dobby (archives, optional)   │
  │  ~/.claude.local-preserved — rocky's pre-existing ~/.claude,    │
  │    kept but no longer live                                     │
  └───────────────────────────────────────────────────────────────┘
```

**Why the tailnet, not the LAN:** `rocky` resolves to a LAN address via mDNS (pre-existing, outside
ViberPit's control). A cert or endpoint minted for `rocky.lan` describes a path the edge never
actually uses once it's pointed at the tailnet name, and produces the exact "certificate does not
match the server name" failure this doc's troubleshooting section covers. Always use the tailnet
identity (`rocky.tail0dd570.ts.net` / `100.69.70.109`), never the bare `rocky` hostname or a
`.lan` name, anywhere in ViberPit config.

## 2. How to tell where a session is running

Every host with an active daemon (the primary, rocky, dobby) can run sessions. To
confirm what a host is running:

```bash
# On rocky — expect ViberPit-managed claude processes for the sessions placed there
ssh tony@rocky 'pgrep -af "claude_agent_sdk/_bundled/claude"'

# On a host whose daemon is stopped — expect NOTHING
pgrep -af "claude_agent_sdk/_bundled/claude"
```

**Do not use a bare `pgrep claude`** to check this. The user's own interactive `claude` CLI running
on dobby's desktop is unrelated to ViberPit and will still show up in a bare `pgrep claude` on
any host — only the `_bundled` path in the process command line identifies a ViberPit-managed
session. If `_bundled/claude` ever shows up on a host whose daemon is stopped, something other than
its fleet daemon spawned it (an in-process or stale local orchestrator) — treat as an incident (see §9).

## 3. mTLS enforcement check

Run from the primary (the edge), using the client material at `/etc/viberpit/tls/`:

```bash
# WITHOUT a client cert — must FAIL
curl -sS --cacert /etc/viberpit/tls/ca.pem https://rocky.tail0dd570.ts.net:9443/info; echo "exit=$?"

# WITH the client cert — must return the daemon's /info JSON
curl -sS --cacert /etc/viberpit/tls/ca.pem \
     --cert /etc/viberpit/tls/client.pem --key /etc/viberpit/tls/client.key \
     https://rocky.tail0dd570.ts.net:9443/info; echo
```

Expected:
- No-cert case: a non-zero curl exit and no JSON body (observed as `curl: (52) Empty reply from
  server`; depending on curl/OpenSSL version this can instead show as `(56) Recv failure:
  Connection reset by peer` — either is a correctly-rejected handshake).
- With-cert case: `{"sha":"<short-sha>","protocol":1,"epoch":"..."}`.

**If the no-cert case ever returns JSON (succeeds), mTLS is not being enforced on rocky's daemon.
Treat this as a security incident, not a config quirk** — stop and investigate
`VIBERPIT_SESSIOND_TLS_CA` / `VIBERPIT_SESSIOND_CLIENT_ALLOWLIST` on rocky before doing anything
else with the daemon.

## 4. Mount health

### 4.0 Credential broker (#2629)

Claude credentials no longer need the `~/.claude-accounts` mount. The edge mints one envelope
per account on the primary (`server/sessions/claude_authority.py`) and pushes them to every runner over
the daemon RPC every 30 s (`creds_sync`, `FleetOrchestrator.push_credentials`). A runner launches
`claude` with the envelope token in `CLAUDE_CODE_OAUTH_TOKEN`, composes no `claudeAiOauth` blob and
never copies anything back into the slot, so it holds no refresh token. Envelopes live in
`$XDG_STATE_HOME/viberpit/state/claude-creds/` (host-local, `0600`) under a 120 s lease: a silent
edge stops NEW launches on the runner once the lease lapses and never touches running sessions.
A runner that lags the authority shows as `fleet.creds_sync host=… behind on accounts=…` in the
edge log.

Verify before unmounting (Principle III): on rocky, `ls ~/.claude-accounts/cfg/<account>/` shows no
`.credentials.json` rewritten after a turn, and the edge log has no `creds_sync … behind` for the host.

The ledger and `accounts.json` ride the same push as the store view (below), so the mount is no longer
needed for anything but the `~/.claude` skills.

MCP OAuth grants ride the same push (#3287): every `creds_sync` carries the shared store's public view
(`mcp_bundles`, no refresh tokens) and the reconcile's purge keys (`mcp_drop`). The runner caches them in
`$XDG_STATE_HOME/viberpit/state/claude-creds/mcp-view.json` and a worker's `read_shared_mcp()` answers
from that cache, so a session composed on rocky gets its MCP tokens without the mount. The runner writes
its account dirs (and offers a terminal `claude mcp login` back to the edge as `mcp_offers`) only once
`~/.claude-accounts` is provably local; while it is the sshfs mount, the primary's publish covers it. After
the unmount, verify one session on rocky connects to an OAuth MCP server (Settings › MCP shows it
Connected for a session on rocky), and that the daemon journal shows `runner mcp view published` after
the first push.

#### Cutover: unmount `~/.claude-accounts` (runner-local account store)

Design: `docs/superpowers/specs/2026-12-07-runner-local-account-store-design.md`. Every `creds_sync`
also carries the primary's account store view (`accounts.json`, `config.json`, `ledger.json`, `store/`).
The worker caches it, materializes it into `~/.claude-accounts` as a plain local directory **only once
that directory is provably host-local** (never while it is still the primary's sshfs mount), and journals
its ledger writes back to the primary. Run on rocky first; dobby follows after a soak (the code is host-agnostic:
the sentinel `~/.claude-accounts/.runner-view` appearing is the "materialized" signal).

Precondition: the daemon on rocky runs this code, has received at least one view (`store-view.json`
present under `$XDG_STATE_HOME/viberpit/state/claude-creds/`, and the daemon journal shows `runner store
view cached; root is shared, not materializing` — while the store is mounted the worker only caches), the
Sessions page shows **no live session on
rocky** (every live session's `CLAUDE_CONFIG_DIR` is on the mount), and the deployed daemon includes
attachments over RPC (landed in PR #3709, design `docs/superpowers/specs/2026-12-08-attachments-over-rpc-design.md`):
the edge pushes a prompt's pasted images to the session's host before the send and pulls a worker's shared
artifacts on first view, so no attachment bytes travel through the mount. A worker's `attachments/`
directory is a cache the daemon sweeps hourly (reference-aware against the shared DB, 24 h grace), so an
operator never has to copy attachment files to a worker or clean them up there.

1. `systemctl stop viberpit-daemon.service` on rocky (drains; nothing to drain by precondition).
2. Keep copies first, then edit (on rocky):

   ```bash
   D=/etc/systemd/system/viberpit-mounts.service.d
   sudo cp $D/source.conf $D/source.conf.pre-cutover
   sudo cp /etc/viberpit/viberpit.env /etc/viberpit/viberpit.env.pre-cutover
   ```

   Edit `viberpit-mounts.service.d/source.conf`: `VIBERPIT_MOUNT_PATHS` lists every default path
   **except** `/home/tony/.claude-accounts`; `VIBERPIT_MOUNT_COHERENT_PATHS=` (empty). Also set
   `VIBERPIT_ARCHIVE_HOME=<archive dir>` in the worker's daemon env, `/etc/viberpit/viberpit.env` (the value is the symlink target
   `readlink ~/.claude-accounts/archive` prints on the primary, under `/mnt/hdd-storage`): the local root
   has no `archive` symlink.
3. `fusermount -u ~/.claude-accounts`; `mkdir -m 0700 ~/.claude-accounts` if the mountpoint dir vanished
   with the mount; `findmnt -T ~/.claude-accounts` must show the root fs.
4. `systemctl start viberpit-daemon.service`. This first start after the unmount is the first time the
   root is local, so boot materializes the cached view at once (the cache survives the restart), before
   the daemon binds its socket: `accounts.json`, `config.json`, `ledger.json` and `store/` exist before
   the first RPC, and the journal shows `daemon boot: runner store view materialized files=N`.
5. Verify: `ls ~/.claude-accounts/store` shows only `*.claude.json`, `claude.shared.json`,
   `mcp.clients.json`; `ls ~/.claude-accounts/cfg/<acct>/` after one launch shows `.credentials.json`
   with `mcpOAuth` and the `projects` symlink into `~/.claude`; a session started on rocky connects to
   an OAuth MCP server (Settings › MCP Connected); its usage sample reaches the primary's ledger within
   30 s (`fleet.creds_sync host=rocky ledger_deltas applied=…` in the edge log); the Accounts page shows
   the same usage on both hosts.
6. Rollback: stop the daemon, restore both files from the step 2 copies, reload, and let the mounts unit
   remount the store from the restored drop-in. The local files are hidden under the mount, nothing to
   clean. The rollback stays safe with the cache and worker role still in place: the remount makes the
   root shared again, so the daemon goes back to `runner store view cached; root is shared, not
   materializing` and never writes the primary's files:

   ```bash
   D=/etc/systemd/system/viberpit-mounts.service.d
   ssh tony@rocky 'sudo systemctl stop viberpit-daemon.service'
   ssh tony@rocky "sudo cp $D/source.conf.pre-cutover $D/source.conf; \
     sudo cp /etc/viberpit/viberpit.env.pre-cutover /etc/viberpit/viberpit.env"
   # both checks: the store is named again (or the pre-cutover file never named it, so compare with the
   # copy) and the cutover-only archive line is gone
   ssh tony@rocky "grep -c claude-accounts $D/source.conf $D/source.conf.pre-cutover; \
     grep -c ARCHIVE_HOME /etc/viberpit/viberpit.env"   # source.conf counts equal each other; ARCHIVE_HOME 0
   ssh tony@rocky 'sudo systemctl daemon-reload && sudo systemctl restart viberpit-mounts.service'
   ssh tony@rocky 'findmnt -t fuse.sshfs'   # ~/.claude-accounts is a mount again
   ssh tony@rocky 'sudo systemctl start viberpit-daemon.service'
   ```

The daemon's `require-mounts.conf` drop-in keeps `Requires=viberpit-mounts.service` (`~/.claude` is still
a hard dependency); only the path list changes, in the host drop-in that already names the source.

Rolling the **edge** back past this release: roll every cut-over worker back first (step 6). An old edge
knows nothing of the store view: it never sends `ledger_acked_seq`, so a cut-over worker's ledger journal
is never acked (it grows without bound and its writes never reach the primary), and it never sends a view,
so the worker's local manifest/config/ledger freeze at the last one it materialized (the worker logs
`runner store view stale …` every 5 min while it keeps launching from them).

Log lines to look for:

- Edge: `fleet.creds_sync host=<h> store view sent digest=…` (fires when the worker acks the new
  digest); `fleet.creds_sync host=<h> ledger_deltas applied=… skipped_seq=… ignored_field=…
  stale_generation=…`; `fleet.creds_sync store view withheld: secret-shaped values or secret-named keys at …` and
  `store view unreadable; pushing envelopes only` (WARNING, at most once per 5 min: the worker keeps its
  last view).
- Worker: `runner store view cached; root is shared, not materializing` (INFO, before the cutover or
  after a rollback); `runner store view materialized files=N`; `daemon boot: runner store view
  materialized files=N age_s=…`; `runner store view stale age_s=…; launches continue from the cached
  manifest` (WARNING, at most once per 5 min: the edge has withheld the view past its lease); `ledger journal appended n=N` (DEBUG); `ledger journal field refused account=…
  field=…` (WARNING); `runner mcp view cleared needs-auth cache servers=… dirs=N`.
- Edge, attachments: `attachments.pushed host=<h> id=… bytes=…` (pushed only when the host reports it does
  not have the file (`attachment_has`), so a file the worker unlinked is sent again);
  `attachments.push_failed host=<h> id=… reason=<no_local_file|unsupported_daemon|put_refused:<code>|transport>`
  (the ONE WARNING per standing failure, throttled — the prompt was refused, the browser shows "attachment
  <file> could not reach the session host <h>" and the HTTP routes answer 409 `attachment_unreachable`);
  `attachments.push_unsupported host=<h>` (INFO, throttled: an old daemon without the RPCs, expected only
  mid-rollout); `fleet.queue_drain host=<h> session=<id> attachments not pushed (<reason>) — left for the
  next tick` (INFO, throttled: the host is still nudged for its other queued rows; the worker's
  `attachments_unserved` guard keeps this one queued); `attachments.pulled id=… bytes=…` (a worker-held
  artifact cached on first view); `attachments.pull_failed host=<h> sha=… reason=corrupt` (WARNING: that
  host's copy failed verification; the pull tries the next host); `attachments.pull_failed id=…
  reason=not_found` (no host holds a good copy; the browser gets the 404); `attachments.pull_refused id=…
  code=…` (INFO, 502 `attachment_corrupt`: defence in depth only — the transport already rejects a corrupt
  copy, so this is reachable only with a bypassed transport).
- Worker, attachments: `attachments.put refused sha=… code=…` (INFO: a pushed blob failed size, type or sha
  verification); `attachments.sweep removed=N dir=…` (INFO, hourly, when the sweep removed anything);
  `session_queue.attachments_unserved id=…` (DEBUG: the worker left a queued entry whose files are not local
  for the edge's push-then-nudge).
- Primary, attachments: `session_queue.attachments_missing id=… — attachment file gone on the primary; entry
  cannot start` (WARNING: the fleet never pushes to the primary, so nothing will repair this; the entry
  stays queued until the file is restored or the session is closed).


Before the cutover (§4.0) rocky depends on sshfs mounts from the primary (thready since 2026-12-03), read
continuously by the daemon; after it only `~/.claude` is a mount. It also needs `~/avd-golden` from the primary and the optional archive mount `/mnt/hdd-storage` from
dobby. `viberpit-mounts.service` establishes them; each host's source is set in its
`viberpit-mounts.service.d/source.conf` drop-in (`VIBERPIT_MOUNT_SOURCE_HOST`,
`VIBERPIT_MOUNT_PATH_SOURCES`), not by the script's built-in default (`deploy/README.md` § "Remote
mounts"). The ones that matter for sessions:

```bash
ssh tony@rocky 'findmnt -t fuse.sshfs'
```

Expect at least the lines below. The `~/.claude-accounts` line exists **before the cutover only** (§4.0); on a cut-over
host it is a local directory and must not appear, so do not remount it:
```
TARGET                      SOURCE                                          FSTYPE     OPTIONS
/home/tony/.claude-accounts tony@100.65.135.111:/home/tony/.claude-accounts fuse.sshfs rw,...   # before the cutover only
/home/tony/.claude          tony@100.65.135.111:/home/tony/.claude          fuse.sshfs rw,...
```

If a mount that this host should have is missing from `findmnt`, or a read against it hangs/errors (`ls
~/.claude-accounts/cfg` on rocky before the cutover), the mount has dropped:

| Mount dropped | What breaks | User-visible symptom |
|---|---|---|
| `~/.claude-accounts` (before the cutover only) | Credentials, ledger, account config unreadable | New sessions fail with `accounts_need_reauth`-style errors even for accounts that are actually fine; existing sessions may error mid-turn if they touch the store |
| `~/.claude` | Shared skills/commands/hooks/plugins gone | Sessions launch but silently run with rocky's stale/empty local skillset instead of the primary's — no error, just wrong behavior (this is the exact bug the mount was added to fix; see `.superpowers/sdd/2026-08-20-rocky-session-host/cross-host-path-audit.md` Finding 1) |

**The `~/.claude` mount caches attributes, so the primary's edits reach rocky late (#3246).** The user memory file
`~/.claude/CLAUDE.md` (D-13) is shared by every account through this mount. Settings › Memory rewrites it
atomically on the primary, but rocky's sshfs attribute cache (600 s) can make a session starting on rocky in that
window see the old file, or a read clipped to the old size. That is the #1005 torn-read pattern. The save
says so ("Sessions on other hosts can take up to 10 minutes to see this change"). #3246 tracks a coherent
mount or a cache bypass for this file.

**Remount:**

```bash
ssh tony@rocky 'sudo umount -l ~/.claude 2>/dev/null; \
  sshfs -o reconnect,ServerAliveInterval=15,ServerAliveCountMax=3 \
    tony@100.65.135.111:/home/tony/.claude ~/.claude'
ssh tony@rocky 'findmnt -t fuse.sshfs'   # confirm it is back
```

(`100.65.135.111` is thready, the primary since 2026-12-03; use whatever the host's
`viberpit-mounts.service.d/source.conf` names.) **sshfs by IP needs the source's host key in
`tony`'s `~/.ssh/known_hosts` under that IP** — an entry under the hostname is not enough. Without
it ssh fails `Host key verification failed`, which sshfs reports only as `read: Connection reset by
peer`. Check with `ssh -o BatchMode=yes tony@100.65.135.111 true` as `tony` on the worker.

After remounting, restart the daemon so any process that opened a file handle across the drop picks
up a fresh view: `ssh tony@rocky 'sudo systemctl restart viberpit-daemon.service'`. The daemon drains
in-flight turns on SIGTERM before it exits (up to ~3 min, ~10 min if a session is mid-compaction —
see `deploy/README.md` § "Stopping / restarting the daemon"), so the command blocks while sessions
finish; that is expected, not a hang.

The `reconnect` sshfs option handles a transient network blip automatically (rocky's daemon unit
also declares `Requires=tailscaled.service`, so it won't even start before the tailnet is up); the
manual remount above is for the case where the mount has actually gone away (e.g. the primary rebooted,
or the sshfs process itself died) rather than just stalled.

**A stalled mount must not stall the daemon (#2852).** A read on a stalled sshfs mount parks in the
kernel until the mount answers. If async code made that read inline, it froze the daemon's event loop
with it. On 2026-10-07 the goal sweep's `helper_env` parked the loop for 88 s in `open()` on the account
manifest, so every RPC timed out, `creds_sync` included. Async code now wraps account-store reads in
`account_store_io` (`server/sessions/account_auth.py`), which runs them on a daemon thread. That read is
abandoned after `VIBERPIT_ACCOUNT_STORE_IO_TIMEOUT_S` (default 30 s), and no more than eight are parked at
once. `server/tests/test_account_store_off_loop.py` fails if a new async caller of `helper_env`,
`pick_helper_config_dir` or `_autopilot_helper_config_dir` skips the wrapper. To find a remaining
culprit, read the `loop_lag stall dump` in the daemon journal. Its main-thread stack names the blocking
call.

### 4.1 Codex state must never live on these mounts

`codex app-server` keeps SQLite + WAL, thread state and shell history under
`CODEX_HOME`. Those two sshfs mounts are the exact conditions that format cannot
survive — #1005 (the attr-cache torn reads that clipped `.claude.json`) is what a
FUSE mount does to a file format that assumes local locking, and a database is far
less forgiving than a JSON file.

Rocky's daemon unit therefore pins Codex homes to systemd's host-local state
directory:

```
Environment=XDG_STATE_HOME=%S/viberpit/state
# → per-account homes under /var/lib/viberpit/state/ccswitch/codex/<account>/
```

This is belt-and-braces, not the only guard: `assert_local_filesystem` refuses a
known network fstype **and** one it cannot prove local, and `ensure_codex_home`
refuses a symlink anywhere in the path — so a home aimed at a mount fails closed
rather than corrupting. But failing closed still costs a session, so keep the
locality explicit.

```bash
# Both must hold on rocky. Expect a local fstype, and no credential cache.
ssh tony@rocky 'findmnt -no FSTYPE -T /var/lib/viberpit/state'   # ext4/xfs, never fuse.*
ssh tony@rocky 'find /var/lib/viberpit/state/ccswitch/codex -name auth.json'   # no output
ssh tony@rocky 'cd /home/tony/GitHub/viberpit && .venv/bin/python -m server.codex.doctor'
```

Rocky is a **worker** (`VIBERPIT_DAEMON_ROLE`), and Codex changes nothing about
that: it obtains short-lived envelopes from the primary's credential authority over
mutual TLS as `codex-runner:rocky` and never holds a refresh token. Full procedure
in `docs/runbooks/codex-credential-authority.md`.

## 5. Deploy

A deploy fans out to **every** host in the fleet registry (`Settings → Fleet`), local and
remote, in a `runners` phase that runs before the edge restart (`server/deploy/runners.py`):

1. `snapshot_deploy` on the host's daemon (best-effort).
2. Bring its checkout to the target: `ssh <ssh_host> git -C <repo_path> fetch --quiet origin`,
   a read-only checkout preflight (HEAD must be on `master` with no commits outside the
   target; otherwise the runner fails at step `checkout`, naming the branch and the local
   commits and saying whether their content is already in the target), `merge --ff-only
   <sha>`, pip (`<repo>/.venv/bin/python -m pip install -e '<repo>[server]'`) only if
   `pyproject.toml`/`uv.lock` changed, then `sync`. The primary's own daemon uses the
   controller's checkout, already updated.
3. Only when daemon code changed — in the deploy's diff, or between the sha this runner's
   daemon is *running* (`/info.sha`) and the target: drain (same caps as before), then
   `sudo -n systemctl restart viberpit-daemon.service`.
4. Verify `/info` reports the target (`checkoutSha`, and `sha` after a restart); `restore_deploy`.

At most two runners are in flight at once. A runner the probe could not **reach** is skipped
(`offline`) and reconciles itself at its next boot (§5.1); one that answered but is *fenced*
by the version-skew or protocol gate is still deployed to — that is what un-fences it. A
runner that fails is
named in the deploy error; the edge still lands, and the failed runner is **fenced from
dispatch** by the probe's version-skew gate (`Fleet` shows `version skew: …`) until you fix
it — the Fleet "Update" button re-runs the same sequence at the deployed sha. Re-running
the deploy also works once the edge is current (Settings › Deploy offers **Retry runners**):
a deploy with nothing new for the edge still finds every runner whose daemon or checkout
is behind the deployed sha and runs it through the lifecycle above, restarting it (with
snapshot and restore) when its own lag touched daemon code.

A runner fenced by the skew gate is still a deploy **target** — reachable, just on the wrong
commit — so the next deploy tries it again. To clear one by hand without a deploy:

```bash
ssh <host> sudo systemctl restart viberpit-daemon.service   # blocks while turns drain
```

The unit's `ExecStartPre` runs `runner_sync` (§5.1), which fast-forwards the checkout to
`deploy_state.deployed_sha`, and the next probe (≤30 s) clears the `version skew` error. The
Fleet "Update" button does the same thing over SSH.

**Running the deploy by hand.** `python -m server.deploy --once` from an interactive shell
must load the service environment first:

```bash
set -a; source /etc/viberpit/viberpit.env; set +a
python -m server.deploy --once
```

The `runners` phase reads the fleet registry from `VIBERPIT_DB_URL`. Unset, the lookup lands
on an empty default database and the deploy **silently fans out to nobody** while reporting
green — every runner is left on the old code. The tell is the warning
`runners: no enabled fleet hosts found — nothing was fanned out`; if you see it, you almost
certainly forgot the `source`.

The deploy records the deployed sha in the `deploy_state` table once the edge is healthy.
`VIBERPIT_DAEMON_SSH_HOST` / `VIBERPIT_DAEMON_SSH_REPO` are no longer read by the deploy;
they only seed the matching host's `ssh_host` / `repo_path` once at edge startup. Set those
two fields in the Fleet UI for every remote runner (the deploy fails loudly with
`unconfigured` for an online runner without them).

### 5.1 Boot-time reconcile

`ExecStartPre=… -m server.deploy.runner_sync` on the daemon unit fast-forwards the checkout to
`deploy_state.deployed_sha` when the runner is behind (clean tree, ff-only, pip if the
lockfile changed, `sync`). It always exits 0: a dirty or diverged checkout is logged at ERROR
(`journalctl -u viberpit-daemon | grep runner_sync`) and the daemon starts anyway, fenced by
the skew gate until you apply the reset recipe below.

**One-time bootstrap on an existing runner:** apply the reset recipe (below), install the
unit file with the new `ExecStartPre` (`sudo cp deploy/viberpit-daemon-remote.service
/etc/systemd/system/viberpit-daemon.service && sudo systemctl daemon-reload`), and restart
the daemon when the Sessions page shows nothing mid-turn.

### A tracked file modified on the runner (auto-recovered)

Nothing is supposed to write to a runner checkout, but things do: one `npm install`
anywhere in the tree rewrites `web/package-lock.json`, and from then on every upgrade of
that host aborts with

```
merge failed (rc=1): error: Your local changes to the following files would be
overwritten by merge: web/package-lock.json
```

Since 2026-09-24 the deploy recovers this itself: `RunnerDeploy._merge` restores **exactly**
the tracked paths git named (`git checkout -- <paths>`) and retries the merge **once**.
Those files are upstream content, and the merge that follows installs the canonical
version of each. The untracked-file collision is a different git message with a
different remedy (deleting files) and is **not** recovered — see #2323. Anything else
dirty in the tree is left alone and still fails the
runner loudly — same stance as `runner_sync`, which refuses to move a dirty checkout at
boot. Look for `checkout dirty, restoring … and retrying the merge once` at WARNING in
the edge's journal; a host that needs it repeatedly has something writing to its
checkout, which is worth finding.

Note `runner_sync` (§5.1) has **not** been given the same recovery: at boot there is no
operator watching, so it still logs and fences rather than discarding anything.

### A hotfixed remote host cannot fast-forward

If you ever patch rocky directly — a branch, a cherry-pick, a copied file — the next
deploy will **fail**, and that is correct. This repo squash-merges, so the branch you
hotfixed with is *not* an ancestor of `master` even after its PR lands, and
`git merge --ff-only <deployed-sha>` refuses rather than discard what looks like
unmerged work.

Recovery is deliberate, not automatic. Verify master actually carries the fix **by
content**, not by trusting that the PR merged:

```bash
# example: confirm the fix you hotfixed with is really in master
git show origin/master:server/sessions/orchestrator.py | grep -c 'def project_dir_name'
git show origin/master:src/viberpit/ledger.py            | grep -c 'os.replace'
```

Then reset the host and restart it:

```bash
ssh tony@rocky 'cd /home/tony/GitHub/viberpit   && git fetch -q origin && git checkout -q master   && git reset --hard origin/master && git branch -D <hotfix-branch>'
ssh tony@rocky 'sudo systemctl restart viberpit-daemon'   # blocks while in-flight turns drain
```

Check for local work first (`git log --branches --not --remotes`, `git stash list`) —
`reset --hard` discards it, and the whole point of `--ff-only` in the deploy is that it
will not make that decision for you.

## 6. Certificate renewal

Server/client certs are valid **825 days**, the CAs **3650 days**. The SAN embedded in the server
cert must stay the tailnet identity, never `rocky.lan`.

**Do NOT re-run `scripts/viberpit-mint-mtls.sh` to renew** — it mints a brand-new CA (and since
issue #841 refuses to run when a fleet CA already exists). Renew by signing a fresh cert with the
existing signing CA per the onboarding runbook, Step 3 Option A
(`docs/runbooks/onboarding-a-session-runner.md`) — that runbook's CA table is the source of truth.
Summary of the fleet CA state (since 2026-10-07, when the Python 3.14 upgrade forced a re-key
because neither earlier CA carried `keyUsage`):

- **All renewals, server and client** (rocky, dobby, thready, any runner, `CN=edge`): sign with `ca3.key`
  (`/etc/viberpit/tls/ca3.key` on the primary — thready since 2026-12-03 — root-only; backed up in 1Password). `ca.pem` and
  `ca-bundle.pem` on every host are both just ca3, so no bundle juggling is needed.
- Verify every new cert with `openssl verify -x509_strict`. That's the check Python 3.13+ applies,
  and plain `openssl verify` passes certs that the daemons will reject.
- The retired CAs (`ca.key` at `/mnt/hdd-storage/ccswitch-ca/` on dobby, a **root-only** directory, and
  `ca2.*`) still exist but nothing chains to them. Do not sign with them.

Distribute renewed material and clean up:

```bash
# server material → the runner being renewed (e.g. rocky)
scp /tmp/mtls-rocky/{server.pem,server.key} tony@rocky:/etc/viberpit/tls/
# renewed client material → the primary (edge)
sudo cp /tmp/mtls-edge/{client.pem,client.key} /etc/viberpit/tls/
sudo chmod 600 /etc/viberpit/tls/*.key
rm -rf /tmp/mtls-*   # never leave cert material in /tmp
```

Then restart both daemons that read TLS material: `ssh tony@rocky 'sudo systemctl restart
viberpit-daemon.service'`, then `sudo systemctl restart viberpit.service` on the primary (the edge holds
the client cert). Confirm with §3's mTLS check afterward.

Do not commit `.pem`/`.key` files. Only `scripts/viberpit-mint-mtls.sh` itself belongs in the repo.

## 7. Rollback to a single-host daemon

> **Predates the 2026-12-03 primary move (and the #852 primary-daemon model).** This was written
> when dobby was the primary and its local daemon was stopped while rocky ran every session. The
> steps below are recast as "the primary" (thready since 2026-12-03), but they have not been re-run
> there: check that thready actually has `remote.conf.pre-rocky` (step 4) and that its daemon is
> not already active before following them. To move the **primary role** itself back to dobby, use
> the rollback in [primary-host-migration.md](primary-host-migration.md), not this section.

Full sequence to move the sessions back onto the primary's local daemon (e.g. rocky is down, or the
cross-host setup needs to be backed out). **Stop rocky's daemon first — two daemons must never run against the same
database at once** (the 2026-06-23 "Ready while working" split-brain).

```bash
# 1. Stop rocky's daemon so it cannot compete with the primary's once re-enabled
ssh tony@rocky 'sudo systemctl stop viberpit-daemon.service'

# 2. On the primary: re-enable and start its local daemon
sudo systemctl enable --now viberpit-daemon.service
systemctl is-active viberpit-daemon.service   # expect: active

# 3. Point the edge back at the local Unix socket — edit /etc/viberpit/viberpit.env:
#      comment out VIBERPIT_SESSIOND_ENDPOINT and the VIBERPIT_SESSIOND_CLIENT_* lines
#      uncomment (or add) VIBERPIT_SESSIOND_SOCKET=/run/viberpit/sessiond.sock
#      also comment out VIBERPIT_DAEMON_SSH_HOST so future deploys restart the local unit
sudo -e /etc/viberpit/viberpit.env

# 4. Also flip the systemd drop-in that pins the edge's daemon endpoint back to the socket.
#    A pre-rocky copy is preserved for exactly this: restore it over the live one.
sudo cp /etc/systemd/system/viberpit.service.d/remote.conf.pre-rocky \
        /etc/systemd/system/viberpit.service.d/remote.conf
sudo systemctl daemon-reload

# 5. Restart the edge
sudo systemctl restart viberpit.service

# 6. Verify
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8787/api/health   # expect 200
pgrep -af "claude_agent_sdk/_bundled/claude"   # start a test session, confirm it's on the primary now
```

To go back to rocky afterward, reverse steps 2-4 (disable+stop the primary's daemon, restore the
`VIBERPIT_SESSIOND_ENDPOINT`/client-cert lines and `VIBERPIT_DAEMON_SSH_HOST`, restore
`remote.conf`'s `Environment=VIBERPIT_SESSIOND_ENDPOINT=...`) and confirm with §2/§3 that sessions
land on rocky again and mTLS is enforced.

## 8. Known limitations

Per `.superpowers/sdd/2026-08-20-rocky-session-host/cross-host-path-audit.md`, these features still
assume the edge and daemon share a filesystem and were **not** fixed by the `~/.claude`/
`~/.claude-accounts` mounts, because they scan the edge host's local process table or filesystem
directly rather than going through a daemon RPC:

| Feature | What you will SEE | Not a bug — known gap |
|---|---|---|
| **Adopt session** (`GET /api/sessions/adoptable`) | The adoptable-candidates list is empty, even when an untracked `claude` process is genuinely running on rocky — because it scans the edge (primary) host's `/proc`, not rocky's. | Yes — `list_adoptable` needs a daemon RPC mirroring the one `POST /adopt` already uses correctly. |
| **Archive-home migration** (Settings → change archive home) | Save reports success ("0 failed"), but no files actually move. Archived session directories live under rocky's `VIBERPIT_HOME`, and the migration's `shutil.move` runs on the edge (the primary), where the source paths never exist. | Yes — silent no-op, not a crash. |
| **Repo picker "cloned" badge** | Always shows as *not cloned*, even for repos genuinely cloned on rocky by an earlier session (`ensure_clone` is lazy/idempotent, so a session still works — the badge is just wrong). | Yes — cosmetic; the `.exists()` check runs against the primary's `.ccswitch/clones`, not rocky's. |

If you see anything **other** than the specific symptom described above for these three features
(e.g. a 500, a traceback, or a crash rather than an empty list / silent no-op / wrong badge), that is
a real bug — do not assume it's covered by this table. The audit lists five more findings (Library
subsystem read/write, attachments, account listing) that were already fixed by mounting `~/.claude`
and `~/.claude-accounts`, or by `fix/cross-host-transcript-replay` (merged) for transcript
view/search/export/live-attach — those should NOT reappear; if they do, that's a regression, report
it as one.

## 9. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `curl: certificate does not match the server name` (or similar SAN error) from the edge to the daemon | Server cert SAN doesn't match `VIBERPIT_SESSIOND_ENDPOINT`'s host — e.g. cert minted for `rocky.lan` while the endpoint uses `rocky.tail0dd570.ts.net` | Re-mint with `scripts/viberpit-mint-mtls.sh <outdir> rocky.tail0dd570.ts.net 100.69.70.109` (§6); verify the SAN before distributing |
| Edge refuses to attach to rocky's daemon / RPC calls fail after a deploy | Protocol-version mismatch — the primary and rocky are running different commits | Compare `curl .../info`'s `"protocol"` field against `python -c "from server.ipc import protocol; print(protocol.PROTOCOL_VERSION)"` on both hosts; they must match. Fix by deploying rocky to the same SHA as the primary (§5 — daemon first, then edge) |
| New sessions fail with reauth/credential errors for accounts that are otherwise fine; or sessions on rocky run with the wrong/old skillset | An sshfs mount dropped | §4 — check `findmnt -t fuse.sshfs` on rocky, remount both, restart the daemon |
| Sessions double-spawn, or the UI shows "Ready" for a session that's actually mid-turn | Both `viberpit-daemon.service` units are active at once — split-brain over one database (the 2026-06-23 incident) | `systemctl is-active viberpit-daemon.service` on **both** hosts — exactly one must be `active`. Stop and `disable` (not just stop) the one that shouldn't be running |
| Health check raises `ALERT[daemon-crashloop-remote]` (urgent push) — "NON-CONVERGING RESTART LOOP" | The daemon fails identically on every `Restart=always` attempt (2026-08-29: six 0-byte modules after a hard reset → `ImportError`, 57 restarts). systemd will never fix it; the watchdog escalates rather than repairs (#816) | Read the alert's diagnostics, then `ssh tony@rocky 'journalctl -u viberpit-daemon.service -n 50'`. If it reports uncommitted changes in the deploy checkout, `git -C /home/tony/GitHub/viberpit-deploy status` — damaged tracked files are restored with `git checkout -- <paths>`; for a broken venv or missing dependency, redeploy. The alert clears once the daemon answers again |
| Rocky's daemon won't start, or is up but can't reach Postgres | Tailscale is down on rocky — the unit declares `Requires=tailscaled.service`, and the DB is only reachable over the tailnet (no LAN listener) | `ssh tony@rocky 'systemctl status tailscaled.service viberpit-daemon.service'`; fix tailscale first, the daemon unit will follow via its `Requires=` |
| Rocky's daemon logs Postgres auth/connection failures specifically (not a tailnet-down symptom) | `pg_hba.conf` on the primary only allows `100.69.70.109/32` for role `ccswitch`/db `ccswitch` — a password change, IP change (if rocky's tailnet IP is ever reassigned), or role/db typo will be rejected | Confirm rocky's current tailnet IP (`tailscale ip -4` on rocky) matches the `pg_hba` entry on the primary; confirm `VIBERPIT_DB_URL` in the env file rocky's daemon actually loads names the primary and matches the role/password/db name the primary's Postgres actually has |
| The mTLS no-cert curl (§3) unexpectedly returns JSON | mTLS is not enforced — `VIBERPIT_SESSIOND_TLS_CA` misconfigured, or the daemon isn't requiring client certs | Treat as a security incident (§3). Check rocky's `viberpit.env` TLS vars and `server/ipc/tls.py`'s `CERT_REQUIRED` wiring before touching anything else |
| Rocky rebooted on its own, with nothing in the journal | A kernel panic or a hardware-watchdog reset | §9.1. Read the pstore records first. `/var/crash` holds only user-space crashes |

### 9.1 Unexpected reboots: where the kernel trace is

Rocky is set up to reboot rather than hang. The kernel cmdline has `softlockup_panic=1
hardlockup_panic=1 hung_task_panic=1 panic=60`, and `watchdog.service` pets the `iTCO_wdt` hardware
watchdog with a 60 s timeout. So a lockup shows up as a reboot, and the last journal line before it
is usually ordinary RPC traffic.

**The crash trace is in pstore, not `/var/crash`.** `efi_pstore` is loaded and registered as the
pstore backend. The kernel writes an oops or panic to EFI variables. At the next boot
`systemd-pstore.service` moves the records into `/var/lib/systemd/pstore/<id>/<n>/dmesg.txt`. Each
`<id>` directory is one record, and its files carry the original oops timestamp. `/var/crash` only
gets apport's user-space dumps. kdump is not installed (`/sys/kernel/kexec_crash_size` is `0`).

```bash
# 1. Every boot, and whether it ended cleanly. journald logs "Journal stopped" as the last
#    line of every clean shutdown. Don't match "Reached target shutdown.target": each user's
#    systemd instance logs that whenever a login session ends, crash or not.
ssh tony@rocky 'journalctl --list-boots --no-pager | tail'
ssh tony@rocky 'for b in -1 -2 -3; do echo "boot $b: $(sudo journalctl -b $b -n 400 --no-pager |
  grep -c "Journal stopped") shutdown markers"; done'

# 2. The archived kernel records, newest last
ssh tony@rocky 'sudo find /var/lib/systemd/pstore -name "dmesg*" -printf "%TY-%Tm-%Td %TH:%TM %p\n" | sort'
ssh tony@rocky 'sudo grep -hE "BUG:|Oops|RIP: 0010|Kernel panic|lockup|blocked for more|Comm:" \
  /var/lib/systemd/pstore/*/*/dmesg.txt | sort -u'

# 3. The same oops in the previous boot's kernel journal, with the minutes that followed
ssh tony@rocky 'sudo journalctl -b -1 -k --no-pager | grep -v "UFW BLOCK" | grep -B2 -A60 "Oops"'
```

A reboot with **no** new pstore record most likely came from the hardware watchdog. An `iTCO_wdt`
reset never enters the kernel's panic path, so nothing is written. A lockup panic normally does
leave a record. EFI variable space is small (tens of KB), and systemd only empties it at boot. If an
earlier oops in the same boot already filled it, a later panic can also leave nothing.

**The health check raises these alerts.** Section 7 of `scripts/viberpit-health-check.sh` (#3753)
runs every minute. It reads the primary's own kernel directly. Then, over SSH, it reads every
enabled fleet host that has an `ssh_host` in the hosts table. All three alerts are urgent:

- `ALERT[kernel-oops-<host>]`: the kernel taint has D (oops), M (machine check) or L (soft
  lockup) set. It repeats every 30 min until the host reboots, because the running kernel can't
  be trusted. Drain the host, read the trace, then reboot it deliberately.
- `ALERT[unclean-boot-<host>]`, sent once per boot: the previous boot has no `Journal stopped`.
- `ALERT[pstore-<host>]`: new records appeared under `/var/lib/systemd/pstore`. This needs
  passwordless sudo on the host. Without it the check is skipped.

`session.memory_high` is not a useful signal here. Every boot since October logs tens to hundreds
of them, including boots that lasted weeks. On 2026-12-12 the last one came about 10 h before the
reset.

#### 2026-12-12 incident (#3750)

- **Last 6 boots all ended uncleanly.** Every boot from Oct 9 to Dec 12 ended without a shutdown
  marker. This is a recurring fault, not a one-off. The deliberate reboots on Oct 7 each end
  in `Journal stopped`, which confirms the check in step 1 works.
- **Oops on 2026-12-09 23:04, three days before the reboot.** Two `git` processes faulted in
  `generic_permission` → `inode_permission` while reading the same inode, at addresses
  `ffff96d6…3852` and the non-canonical `ffff14d6…3852`. Both died with IRQs disabled, which taints
  the kernel `D`. The two addresses differ only in the high bits, so a pointer inside an in-memory
  inode was corrupted. That points to RAM (rocky's 2 × 16 GB is non-ECC, so nothing reports bit
  flips) or a kernel bug on `7.0.0-38-generic`.
- **No record for the reboot itself.** The kernel journal shows no lockup, hung-task or MCE lines
  between the oops and the reset at 22:06:50.
- **Open:** run memtest86+ on rocky (a person at the console, several passes), and decide whether to
  install kdump (`kdump-tools` plus a `crashkernel=` reservation, which needs a reboot) to get a
  full vmcore.

## Reference: live config (as of the 2026-08-20 cutover)

A snapshot from when dobby was the primary. Since 2026-12-03 rocky's `VIBERPIT_DB_URL` names the
primary (thready, `100.65.135.111`) instead, and the edge-side additions live on thready.

Rocky's `/etc/viberpit/viberpit.env` (secrets redacted):
```
VIBERPIT_DB_URL=postgresql+asyncpg://ccswitch:<redacted>@100.102.11.121:5432/ccswitch
VIBERPIT_MASTER_KEY=<redacted>
VIBERPIT_SESSIOND_ENDPOINT=https://rocky.tail0dd570.ts.net:9443
VIBERPIT_SESSIOND_TLS_CERT=/etc/viberpit/tls/server.pem
VIBERPIT_SESSIOND_TLS_KEY=/etc/viberpit/tls/server.key
VIBERPIT_SESSIOND_TLS_CA=/etc/viberpit/tls/ca.pem
VIBERPIT_SESSIOND_CLIENT_ALLOWLIST=edge
VIBERPIT_ENABLE_XVFB=true
```

Dobby's (then the primary's) `/etc/viberpit/viberpit.env` additions for the cutover (secrets redacted):
```
VIBERPIT_SESSIOND_ENDPOINT=https://rocky.tail0dd570.ts.net:9443
VIBERPIT_SESSIOND_CLIENT_CERT=/etc/viberpit/tls/client.pem
VIBERPIT_SESSIOND_CLIENT_KEY=/etc/viberpit/tls/client.key
VIBERPIT_SESSIOND_CLIENT_CA=/etc/viberpit/tls/ca.pem
VIBERPIT_DAEMON_SSH_HOST=tony@rocky
```

`deploy/viberpit-daemon-remote.service` is installed on rocky as `/etc/systemd/system/viberpit-daemon.service`
(the primary, and dobby as a worker since 2026-12-03, run the local `deploy/viberpit-daemon.service`
from the deploy checkout — the two files are not interchangeable; never install the remote unit on
dobby or the primary, or the local one on rocky).
