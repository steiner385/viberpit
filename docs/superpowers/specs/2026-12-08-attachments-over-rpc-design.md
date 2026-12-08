# Attachments over the daemon RPC

**Status:** implemented in PR #3709 (2026-12-08); design approved by the owner in conversation
(with worker-side cleanup included). Follow-up to `2026-12-07-runner-local-account-store-design.md` §6a; the rocky cutover
(runbook §4.0) is gated on this landing.

## Intent

Pasted images and shared artifacts must keep working once a worker's `~/.claude-accounts` is a
local directory (PR #3703). Today their bytes cross hosts only because `attachments/` sits under
the shared account-store mount: the edge's upload route writes a file the owning daemon later
opens for the model, and a worker's `share_artifact` / Codex image ingest writes a file the edge
later serves. The owner decided on 2026-12-07 to carry those bytes over the daemon RPC the edge
already holds to every daemon, so neither direction depends on a shared filesystem.

## How it works today (verified in code)

- **Upload (edge):** `server/api/attachments.py` sniffs the type, enforces 10 MB / 5 per
  message, writes `attachments_dir()/<sha256>.<ext>` via `attachments.write_content`, and
  inserts an `Attachment` row (`id`, `session_id`, `turn_id`, `media_type`, `filename`,
  `byte_size`, `sha256`, `uploaded_by`). The DB is the shared Postgres: rows are visible on
  every host; only the bytes are host-local.
- **Prompt (owning daemon):** `SessionOrchestrator.send_prompt` (and `create_session` with
  `attachment_ids`) calls `attachments.resolve_and_bind`, which binds rows to the session and
  turn and returns descriptors with `path = storage_path(sha, media_type)` under *that daemon's*
  `attachments_dir()`. `claude_driver.py` opens `im["path"]` to build the base64 image block;
  the Codex driver reads the same path.
- **Ingest (owning daemon):** `server/sessions/artifacts.ingest_image` (share_artifact kind
  `image`, SendUserFile) and `server/codex/images.py` call `attachments.store_attachment`, which
  writes bytes locally and inserts a row bound to the session.
- **Serve (edge):** `GET /api/attachments/{id}` loads the row and returns `FileResponse` of the
  edge's local `storage_path`, 404 "attachment file missing" otherwise.
- **Delete:** `delete_for_session` runs on the daemon that archives or permanently deletes the
  session (`orchestrator.py` ~33379) and unlinks *its* local file only when no row still
  references the sha; the edge's lifespan tick runs `sweep_orphans` (rows with no session, older
  than a day). Both are reference-aware against the shared DB.
- **Routing:** `FleetOrchestrator._make_per_session` resolves a session's host
  (`_host_for(session_id)`, cached, self-healing on "unknown session") and calls the method on
  that daemon's `RemoteOrchestrator`; the primary's own daemon shares the edge's filesystem.
- **RPC plumbing:** daemon side `register_rpc(app, name, handler)` in `server/ipc/*_rpc.py`
  with handlers threaded for blocking IO; client side a method on `RemoteOrchestrator`
  (`server/sessions/remote.py`) calling `self._client.call(name, **params)`. Payloads are JSON;
  no explicit body limit is configured on the daemon, so this design bounds its own.

## Goals

1. A prompt with attachments sent to a session on a cut-over worker reaches the model with the
   images, with no shared filesystem.
2. An artifact or image a worker session shares is served by the edge, with no shared
   filesystem.
3. Attachment bytes on a worker are a cache that is cleaned up: files no row references are
   removed on every host, so neither the edge's nor a worker's `attachments/` grows without bound.
4. Single-host deployments and the primary's own daemon behave exactly as today.

## Non-goals

- Streaming or chunked transfer. Attachments are ≤ 10 MB and almost always small images; one
  JSON RPC per attachment is enough.
- Replicating attachments to every host eagerly. Bytes move only where a session needs them
  (push) or where the browser asks for them (pull).
- Moving `attachments_dir()` off `root()`. The path stays; the mount dependency goes.

## Anti-goals

- A payload the receiving side trusts without checking: every received blob is re-sniffed and
  its sha256 recomputed before it is written under a name derived from them.
- Any new wire field or file that could carry a credential. Attachments are user content only.
- A worker reaching out to the edge. Workers have no client identity toward the primary
  (broker spec §2); everything is edge-initiated.

## Constraints

- Constitution II (per-process isolation, one authority), IV (security-first), V (TDD), VI (one
  implementation per concept: `write_content` stays THE write path, `resolve_and_bind` THE
  binding path, `_unlink_if_unreferenced` THE delete rule).
- Existing limits are reused verbatim: `attachments.MAX_BYTES` (10 MB) per attachment,
  `MAX_PER_MESSAGE` (5). A pushed or pulled blob larger than `MAX_BYTES` is refused.
- Old daemons without the new RPCs must not break the edge: a missing-method error logs a
  WARNING naming the host and falls back to today's behaviour (push skipped; serve 404s).
- Logs carry attachment ids, shas, hosts and byte counts, never content.

## Approaches considered

### Transport (owner decision 2026-12-07: **bytes over the daemon RPC**)
- **Bytes over the daemon RPC** — completes the no-mount goal; two RPC additions.
- A narrow sshfs mount of `attachments/` only — zero code, but a FUSE mount stays under the
  account root and a stall there stalls attachment IO.
- Accept the regression — visible breakage on workers.

### Edge → worker mechanics (designer's call: **push before send**)
- **Push before send.** The edge, when it forwards a `send_prompt` or `create_session` carrying
  attachment ids to a remote host, first pushes each attachment's bytes with a dedicated RPC,
  then forwards the send unchanged. One extra round trip per *new* attachment, no change to the
  send contract, and the edge already holds the bytes.
- Send, learn what is missing, re-send with bytes — a second round trip on every first use and a
  protocol change to the send reply; the spec's sketch, superseded here.
- Always inline the bytes in the send — base64 inflates every prompt that carries ids and
  re-sends bytes the worker already has.

### Worker → edge mechanics (designer's call: **pull on serve, cached**)
- **Pull on serve.** The edge pulls the bytes from the owning daemon the first time
  `/api/attachments/{id}` finds no local file, writes them with `write_content`, and serves.
- Push on ingest (daemon → edge) — workers cannot call the edge (anti-goal).
- Eager edge pull on the artifact event — tighter coupling to the event stream for a case the
  lazy pull covers; a later enhancement if sweeps race the first view.

### Cleanup (owner decision 2026-12-08: **include now**)
- **Reference-aware file sweep on every host** (chosen): unlink `attachments/` files whose sha no
  `Attachment` row references, older than a grace period, on a periodic loop in the daemon and
  in the edge's existing tick.
- Edge-driven unlink RPCs on delete — one more RPC and a fan-out the edge cannot complete when a
  host is down; the sweep converges without it.
- Leave worker copies forever — rejected by the owner.

## Design

### 1. Three daemon RPCs (`server/ipc/attachments_rpc.py`, registered from `serve.py`)

- `attachment_put(sha256: str, media_type: str, data_b64: str) -> {"stored": bool}`. The
  handler decodes, refuses anything over `MAX_BYTES`, requires `sniff_media_type(head)` (or
  `_DECLARED_ONLY` membership for text types) to agree with `media_type`, recomputes the
  sha256 and refuses a mismatch, then `write_content(data, media_type, sha256=sha)` (idempotent:
  an existing file is not rewritten). Blocking IO runs in a thread. Errors are reported as RPC
  errors with a code (`attachment_too_large`, `attachment_type_mismatch`,
  `attachment_sha_mismatch`), never by raising out of the daemon.
- `attachment_bytes(sha256: str, media_type: str) -> {"data_b64": str} | None`. Returns the
  local file's bytes when `storage_path(sha, media_type)` exists and is ≤ `MAX_BYTES`, else
  `None`. The handler validates `sha256` is 64 hex chars and `media_type` is a known key of
  `_EXT` before touching the filesystem, so a path can never be built from wire input that is
  not a sha.
- `attachment_has(sha256: str, media_type: str) -> {"present": bool}`. Whether
  `storage_path(sha, media_type)` exists on this host right now — the push's skip test. Same
  validation as `attachment_bytes`, before any path is built. An existence check rather than an
  edge-side memory, because the worker legitimately unlinks files inside any remembered window
  (`delete_for_session` when no row references the sha; the cutover swapping in an empty local
  `attachments/`), and a skipped push then kills the turn on the daemon's `open(im["path"])`.

Client side: `RemoteOrchestrator.attachment_put(session_id, *, sha256, media_type, data_b64)`,
`RemoteOrchestrator.attachment_bytes(session_id, *, sha256, media_type)` and
`RemoteOrchestrator.attachment_has(session_id, *, sha256, media_type)`; the `session_id`
exists only so `FleetOrchestrator._make_per_session` can route to the owning host (the handlers
ignore it). All three are added to the per-session method list in `FleetOrchestrator`.

### 2. Push before send (edge, `FleetOrchestrator`)

`FleetOrchestrator.send_prompt(session_id, text, *, attachment_ids=…)` and
`create_session(…, attachment_ids=…)` gain a pre-step `_push_attachments(session_id, host, ids)`:

- Skipped when `host == self._primary` (same filesystem), when `ids` is empty, or when the
  session is being moved (the move saga re-sends).
- For each id (capped at `MAX_PER_MESSAGE`): load the `Attachment` row; skip ids without a row
  (today's behaviour: `resolve_and_bind` ignores unknown ids); ask the host `attachment_has`
  and skip when it reports `present`; else read the edge's local `storage_path(sha,
  media_type)`, base64 it and call `attachment_put` through the per-session route. The blob is
  pushed only when the host reports it does not have the file — no edge-side ledger: the
  daemon's answer about its own disk is the single source of truth, so a sweep, a delete or a
  wiped disk is simply observed on the next prompt.
- **Owner decision 2026-12-08: a push that fails refuses the prompt.** The edge's own file
  missing, a daemon that does not know the RPC (`DaemonError.err_type == "UnknownMethod"`), a
  refused put, or a transport failure all raise a typed `PromptRejected(code="attachment_unreachable",
  message="attachment <name> could not reach the session host <host>")` **before** anything is
  sent, so nothing reaches the model and no turn crashes on a missing file (the Claude driver
  opens `im["path"]` without a guard, and the Codex driver's `read_bytes` raises `OSError`;
  neither tolerates a missing file, and making them do so would change single-host behaviour
  too). The WebSocket bridge and the HTTP send route surface it to the composer the way they
  surface other typed refusals, with the attachment's filename and the host in the message.
  Each refusal logs `attachments.push_failed host=%s id=%s reason=%s` (reason ∈
  `no_local_file`, `unsupported_daemon`, `put_refused:<code>`, `transport`) — the ONE WARNING
  per standing failure, throttled per `(host, id)` so a queued row re-pushed every drain tick
  warns once per window. Every other line on the path is INFO or below: `attachments.push_unsupported
  host=%s` (INFO, throttled per host: an old daemon lacks both RPCs, so `attachment_has` is the
  one it fails) and, for a queued entry (§2a), `fleet.queue_drain host=%s session=%s attachments
  not pushed (%s) — left for the next tick` (INFO, throttled). A failed push never blocks the
  host's nudge: the other queued rows' files are still pushed, the host is nudged for them, and
  the worker's `attachments_unserved` guard keeps the un-pushed row queued.

### 2a. Queued sessions (builder check, designer's call)

A `create_session` with attachment ids on a full fleet is parked by
`FleetOrchestrator._queue_for_capacity`; the entry keeps `attachment_ids`, and *whichever daemon
frees a slot* starts it and sends the first prompt daemon-locally — the edge's `create_session`
pre-step never runs for it. Rule: the edge pushes the entry's attachments to a host **right
before it nudges that host** with `maybe_start_queued` (`drain_queue_once` knows the candidate),
skipping blobs the host already reports present. A host that does not take the entry has done one bounded,
idempotent write; that is a deliberate, narrow exception to the "no eager replication" non-goal,
limited to queued entries that carry attachments. Entries queued before this deploy follow the
same path on their next nudge.

### 2b. Pushing at create (builder check, designer's call)

At `create_session` no row-to-host binding exists yet; the push happens inside the fleet
dispatch once the host is chosen (`_dispatch`, before the daemon call), not via `_host_for`.
A create parked by `_queue_for_capacity` takes the same path when its queued row is persisted
on a worker; a failed push there surfaces as the attachment refusal (409
`attachment_unreachable`), never as the capacity verdict `NoHostAvailable`.

### 3. Pull on serve (edge, `server/api/attachments.py::serve_attachment`)

When the local file is missing: if the row has a `session_id` and the app runs the fleet
orchestrator, call `sessions.attachment_bytes(row.session_id, sha256=row.sha256,
media_type=row.media_type)`; on bytes, `write_content` locally, then serve as today. The
transport (`pull_attachment`) verifies each host's copy — size ≤ `MAX_BYTES`, sniffed type,
recomputed sha — and on a mismatch logs the WARNING `attachments.pull_failed host=%s sha=%s
reason=corrupt`, tries the next host, and returns `None` when no host has a good copy. `None`,
an unknown-method error, an unreachable host or a session whose host is unknown → the existing
404 `attachment file missing` (INFO log with id). The route re-verifies once more before
writing and answers 502 `attachment_corrupt` on a mismatch, but that is defence in depth only:
the transport's verification makes it unreachable without a bypassed transport. The pull is one
`await` in the request path; the file is written once and later requests serve locally.

**Moved sessions (builder check, designer's call):** the move saga carries no attachment bytes
and `Attachment` has no host column, so an artifact shared on host A before a move to B is not
on B. The pull therefore asks the session's current host first and, when it answers `None`,
asks every other reachable non-primary host once (the fleet is three hosts; one `attachment_bytes`
each is cheap), caching the first hit. Only when no host holds the bytes does the 404 stand.
The client call is host-addressed (`orch_for_host(host).attachment_bytes(...)`) with the
session's host as the first candidate; `session_id` is no longer the routing key for the pull.
The push keeps per-session routing because the target is exactly the daemon that will run the
prompt.

**Unknown method detection (builder check, answered from code):** an old daemon answers an
RPC it does not know with a `DaemonError` whose `err_type == "UnknownMethod"`; that is the
"unsupported" signal for both directions, distinct from `DaemonUnavailable`.

### 4. Cleanup: reference-aware file sweep on every host

`attachments.sweep_unreferenced_files(db, *, older_than_seconds: int = 86400) -> int`:
list `attachments_dir()` for `<64-hex>.<ext>` files older than the grace (mtime), query
`Attachment.sha256 IN (...)` in chunks, unlink files whose sha has no row (dedup-safe: a sha with
any row anywhere stays). Returns the count. The grace covers an in-flight upload (row inserted
after the file) and an in-flight push (file written before the first prompt binds a row — the
upload already created the row, so this is belt and braces).

Callers: a new daemon loop `_attachment_sweep_loop(interval=3600.0)` started in
`SessionOrchestrator.start()` beside the janitor on every host — the primary's daemon shares the
edge's `attachments_dir()`, so one loop per host covers the edge's files too (no edge-side loop;
the edge's `sweep_orphans` is a startup pass, not a tick, and stays as it is) — plus one call at
edge startup next to `sweep_orphans` (`server/app.py` ~410) so a long-idle edge catches up at boot.
Every daemon has DB access (workers use the shared Postgres). Logged at INFO when it removed
anything: `attachments.sweep removed=%d dir=%s`.

### 5. Wire compatibility and the primary

- New edge, old daemon: `attachment_has`/`attachment_put`/`attachment_bytes` fail with an
  unknown-method RPC error. On the push side that is the `unsupported_daemon` refusal of §2
  (the prompt or create is refused, 409 `attachment_unreachable`; a queued row is left for the
  next tick), logged `attachments.push_unsupported host=%s` once per host per window at INFO
  under the one `push_failed` WARNING. On the pull side the host is skipped like one that
  answered `None`.
- Old edge, new daemon: unused RPCs; nothing changes.
- The primary's daemon shares the edge's `attachments_dir()`: no push, and the pull finds the
  file locally first.

### 6. Observability

Edge: `attachments.pushed host=%s id=%s bytes=%d` (only for a blob the host lacked),
`attachments.push_failed host=%s id=%s reason=%s` (the one WARNING, throttled),
`attachments.push_unsupported host=%s` (INFO, throttled), `fleet.queue_drain host=%s session=%s
attachments not pushed (%s) — left for the next tick` (INFO, throttled), `attachments.pulled
host=%s sha=%s bytes=%d`, `attachments.pull_failed host=%s sha=%s reason=%s` (WARNING only for
`corrupt`), and from the serve route `attachments.pulled id=%s bytes=%d` / `attachments.pull_failed
id=%s reason=not_found`. Daemon: `attachments.put refused sha=%s code=%s`, `attachments.sweep
removed=%d dir=%s`, `session_queue.attachments_unserved id=%s` (DEBUG, worker) and
`session_queue.attachments_missing id=%s` (WARNING, primary: the fleet never pushes there, so a
missing file is a standing fault).

## Decisions

Owner (2026-12-07/08): bytes over the daemon RPC; worker-side cleanup included; a failed push
refuses the prompt with a clear error rather than sending without the image or teaching the
drivers to skip a missing file.

Mine, for the owner to check:
- Push before send rather than missing-then-re-send.
- One attachment per RPC, bounded by `MAX_BYTES`; no chunking.
- Pull on serve is lazy and cached; no eager pull on the artifact event.
- Queued entries get their attachments pushed to a host right before that host is nudged (a
  bounded exception to "no eager replication").
- The pull is host-addressed: the session's current host first, then every other reachable
  non-primary host once (moves carry no attachment bytes).
- The sweep grace is 24 h, the daemon cadence 1 h; the push has no edge-side memory — it asks
  the host (`attachment_has`) every time (whole-branch review, Important 1).
- The push keeps per-session routing; the pull does not.

## Left to the builder

- Exact RPC error-code plumbing (how `server/ipc/daemon.py` surfaces handler errors as codes)
  and the shape of the typed `PromptRejected` refusal on the WebSocket bridge and the HTTP send
  route (reuse the existing typed-refusal path those surfaces already have; do not add a parallel
  one). Note the `images`-vs-`attachment_ids` positional mismatch between
  `RemoteOrchestrator.send_prompt` and `SessionOrchestrator.send_prompt` when threading ids.
- Test fixtures: a two-host fake router driving `FleetOrchestrator.send_prompt` with a fake
  `RemoteOrchestrator` recording `attachment_put` calls; a `TestClient` serve test with a fake
  fleet orchestrator returning bytes; a sweep test with real files and rows in `isolated_db`.
- Runbook §4.0: tick the attachments precondition and add the two log lines to the "log lines"
  list; `docs/product/features/attachments.md` (if it exists) gets a paragraph on cross-host
  transport.
