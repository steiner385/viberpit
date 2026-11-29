# Account Parity — design

Date: 2026-11-29 · Status: draft for owner approval · Project 1 of 2 (project 2, cross-account
session access from Claude Desktop, is brainstormed separately after this ships)

## Intent and the why

The operator holds several claude.ai Max/Ultra accounts for one reason: a single account's weekly
token allowance is too small. Otherwise they want to **treat all accounts as one account**. Today a
session that ViberPit rotates onto a different account silently loses capabilities, and the
claude.ai web/desktop apps look different depending on which account is signed in.

Success: whichever account a ViberPit session runs on, it has the same skills, agents, plugins,
MCP servers and claude.ai connectors; and every claude.ai account has the same connectors (and,
where the platform allows, the same uploaded skills), without the operator hand-copying them.

## Current state (verified 2026-11-29)

- Per-account `CLAUDE_CONFIG_DIR`s (`~/.claude-accounts/cfg/<account>`) are composed at spawn by
  `src/viberpit/configdir.py`. `SHARE_ALLOWLIST` (line ~32) symlinks `plugins`, `commands`,
  `settings.json`, `settings.local.json`, `projects`, `file-history`, `CLAUDE.md`,
  `output-styles` from `~/.claude`.
- **Not shared:** `skills/` and `agents/`. Both exist in `~/.claude` but no account dir links them.
- MCP **server definitions** are shared: `compose_claude_json` overlays `mcpServers` from
  `store/claude.shared.json` (fed by `accounts._merge_shared_claude_json`). MCP **OAuth** is shared
  via the `store/mcp.shared.json` bundle store (`creds.capture_cfg_mcp` / `publish_mcp`). Account
  dirs that have not spawned recently show stale lists — that is expected, not a bug.
- **claude.ai connectors** are per account, held by Anthropic. The CLI lists them with the
  account's OAuth token (needs scope `user:mcp_servers`):
  `GET {BASE_API_URL}/v1/mcp_servers?limit=1000&include_additional_installs=true`, headers
  `anthropic-version: 2023-06-01`, `anthropic-beta: mcp-servers-2025-12-04`. Each entry carries
  `id`, `display_name`, `url` (e.g. `https://gmailmcp.googleapis.com/mcp/v1`), `directory_entry_id`
  (set for directory connectors, null for custom ones), `enterprise_managed`, `eligible`, and more.
  Sample (tony@cairnea.com): Claude Docs, Pollinations, Recraft, Hugging Face (+Spaces), Google
  Calendar, Gmail, Google Drive. The CLI proxies connector calls through Anthropic
  (`/v1/mcp/{server_id}`); the connector's own OAuth tokens are held server-side and never leave
  Anthropic.
- The CLI only **reads** that list. No public or CLI-used endpoint creates a connector or uploads a
  skill on another account.

## Goals

1. Every account dir shares `skills/` and `agents/` exactly as it shares `plugins/` today.
2. A **parity view** (Library page, on the existing Sessions-style master/detail chassis) showing,
   per item × account, present / missing / not-eligible for: claude.ai connectors and claude.ai
   skills (if enumerable), alongside the already-shared local items for completeness.
3. **Lift**: any claude.ai connector can be promoted into ViberPit's shared `mcpServers` (its
   `url`, transport `http`), so every session on every account has it. Its OAuth login happens
   once through the existing MCP OAuth flow and is shared by the bundle store.
4. **Auto-copy (experimental)**: ViberPit adds a missing connector (and skill, if possible) to a
   claude.ai account directly, behind an off-by-default kill switch.

## Non-goals

- Syncing conversations, projects, memories or chat history between claude.ai accounts (that is
  project 2 territory or out of scope).
- Pooling or balancing usage itself — rotation already exists.
- Copying connector OAuth tokens between claude.ai accounts (impossible; they never leave
  Anthropic). Auto-copy installs the connector; each account may still need a one-time "Connect".

## Anti-goals (failure even if it "works")

- A session ends up with the same connector **twice** (the claude.ai copy and a lifted copy),
  doubling tool lists and confusing the model.
- Auto-copy writes anything to a claude.ai account the operator did not ask for, or silently
  deletes a connector.
- The experimental surface breaks a session spawn or the Library page when Anthropic changes
  the private endpoint — it must fail closed and visibly, never take sessions down.
- Any OAuth token (claude.ai or MCP) is logged, sent to the web UI, or written outside the
  existing 0600 stores.

## Constraints

- Constitution I: auto-copy uses an undocumented vendor surface → gated, experimental, kill
  switch `VIBERPIT_ENABLE_CLAUDEAI_SYNC` (default false), documented ToS caveat like Copilot's.
  III: the write endpoints must be verified against the real service in a spike before any code
  depends on them. II: one credential authority — reads/writes use each account's existing token
  from the creds store; nothing new is persisted.
- New settings use the `VIBERPIT_` prefix (brand ratchet).
- Worker hosts never write shared stores (existing `fleet_role.is_worker()` rule) — lift and
  auto-copy run on the authority only.
- Reads of `/v1/mcp_servers` are the same call the CLI makes; rate them modestly (cache per
  account, refresh on demand + a slow background interval).

## Approaches considered

- **A. Lift and report** — local sharing + parity view + lift connectors into shared MCP.
  Supported pieces only; web/app parity left as a checklist with deep links.
- **B. Report only** — local sharing + parity view. Sessions still lose connectors on rotation.
- **C. A plus auto-copy** — A, plus experimental writes to each claude.ai account. **Chosen by the
  owner (2026-11-29)**: they want the accounts to genuinely behave as one, including in the
  claude.ai apps, and accept that the auto-copy half is experimental and may break.

## Decided design

1. **Local share** — add `skills` and `agents` to `SHARE_ALLOWLIST` as user-authored dirs
   (`SHARED_USER_DIRS` semantics: link only once the shared dir exists; an account's private real
   copy is kept, never deleted or merged, and surfaced in the parity view as "private copy").
2. **Connector inventory** — a server module (e.g. `server/claudeai/connectors.py`) that, per
   Anthropic account, fetches and caches the connector list (fields above; never the token).
   Non-Anthropic accounts (Copilot, ChatGPT/Codex) are excluded. An account whose token lacks
   `user:mcp_servers` shows "needs re-login" rather than "no connectors".
3. **Identity of a connector across accounts** — `directory_entry_id` when set, else normalized
   `url`. (Two entries with the same URL but different names — e.g. "Hugging Face" vs "Hugging Face
   Spaces" — are the same connector for parity purposes.)
4. **Lift** — a Library action "Use in all sessions" writes `{type: "http", url}` into
   `store/claude.shared.json` `mcpServers` under a stable name, then offers the existing MCP
   login. **Dedupe:** when a connector is lifted, sessions must not also receive the claude.ai copy.
   Mechanism is the builder's to verify against the installed CLI (candidates: the CLI's per-project
   `disabledMcpServers` list that `trust_project` already writes, or an env/setting that disables
   claude.ai connectors wholesale once all are lifted).
5. **Auto-copy** — behind `VIBERPIT_ENABLE_CLAUDEAI_SYNC`. Owner-initiated per item ("Add to
   account X" / "Add to all missing"), never automatic on a timer in v1. Every write is audited
   (existing audit log). Failure shows the error on the item and falls back to the deep-link
   checklist. Never deletes.
6. **Parity view** — rows = items, columns = accounts; cell states present / missing / private
   copy / not eligible / needs re-login / unknown (fetch failed). Missing claude.ai cells offer
   "Add" (when the switch is on and the spike proved the endpoint) or "Open on claude.ai".

## Upstream identities differ between accounts (owner, 2026-11-29)

Some claude.ai accounts are connected to **different** upstream identities (e.g. a work Google
account on one, personal on another). Therefore:

- **Lift is never automatic or bulk.** It is an explicit per-connector owner action with a
  confirmation stating that every session on every account will then use one sign-in. There is no
  "lift all".
- A connector that is not lifted stays **per-account**: each claude.ai account keeps its own copy
  and its own sign-in, sessions keep receiving the claude.ai copy of whichever account they run on,
  and dedupe never touches it.
- **Auto-copy installs, never signs in.** Copying a connector to another account adds it there;
  the owner connects it to the right upstream identity on that account. The parity cell then shows
  "needs Connect" until that happens.
- The parity view marks lifted connectors as "shared (one sign-in)" and others as "per account",
  so the owner can see at a glance which identity model each connector uses.

## Calls made by the author (owner may override)

- **Worker hosts get parity too.** Sessions rotated onto rocky must see the same skills, agents and
  lifted connectors. Treating accounts as one implies treating hosts as one here. No new
  propagation is needed: rocky mounts dobby's `~/.claude` and `~/.claude-accounts` over sshfs
  (`docs/runbooks/rocky-session-host.md`), so shared links and `store/claude.shared.json` reach it.
- **"Missing" = the union.** The reference set is the union of every account's connectors plus
  ViberPit's shared `mcpServers`; "Add to all missing" targets that union. Pushing a ViberPit-only
  server *to* claude.ai is in scope but only through the experimental auto-copy.
- **"Needs Connect" is its own cell state** when the list exposes it; dedupe of a claude.ai copy
  turns on only after the lifted server's own login has succeeded, so a failed lift never leaves a
  session with neither copy.
- **Lifted connectors are ordinary shared servers**: they follow repo-scope MCP rules
  (`server/mcp_scope/`) like any other `mcpServers` entry. Dedupe must not depend on repo-scope
  being on; when it writes `disabledMcpServers` it goes through the same single writer and merges
  with the scope result.

## Left to the builder

- **Spike first (gates item 5 and claude.ai skills entirely):** find and verify, against the real
  service with a throwaway connector, the create call for a connector on an account (directory and
  custom) and whether claude.ai skills can be listed/uploaded with the CLI OAuth token or only with
  the web session. Record findings in `docs/superpowers/specs/spikes/`. If no token-based write
  exists, auto-copy ships as the checklist only and the switch stays dormant — do not fall back to
  browser automation without coming back to the owner.
- The dedupe mechanism in item 4, verified from the installed CLI binary.
- Lift naming (stable key from display name), cache TTL, refresh cadence, the exact Library
  layout within the existing chassis.
- Whether directory connectors whose upstream does not support direct client OAuth (e.g. Google's
  MCP endpoints may require a registered client) can be lifted; unliftable ones show "claude.ai
  only" and rely on auto-copy/checklist.
- Tests: TDD per the constitution; the network client behind a fake; Postgres suite only if a
  model is added (prefer no new model — cache in memory or a JSON store file).
