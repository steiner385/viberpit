# Account Parity Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make every claude.ai account behave as one: shared skills/agents, a per-account parity
view of claude.ai connectors, per-connector "lift" into ViberPit's shared MCP servers, and an
experimental, off-by-default auto-copy of connectors onto other claude.ai accounts.

**Architecture:** Local sharing extends `src/viberpit/configdir.py`'s allowlist. A new
`server/claudeai/` package owns the connector inventory (read via each account's OAuth token, the
same call the CLI makes), the parity matrix, the lift registry and the gated writer. Routes hang
off the existing `/api/library` router; the UI is a new Settings section beside `McpSection`.

**Tech Stack:** Python 3.12, FastAPI, httpx, pytest · React + TS + React Query + vitest.

**Spec:** `docs/superpowers/specs/2026-11-29-account-parity-design.md`

## Global Constraints

- Kill switch `VIBERPIT_ENABLE_CLAUDEAI_SYNC`, default `false`; gates every claude.ai **write**. Reads and lift are not gated by it.
- New settings take the `VIBERPIT_` prefix (brand ratchet).
- Connector list call: `GET {BASE_API_URL}/v1/mcp_servers?limit=1000&include_additional_installs=true`, headers `Authorization: Bearer <token>`, `anthropic-version: 2023-06-01`, `anthropic-beta: mcp-servers-2025-12-04`; token needs scope `user:mcp_servers`.
- Connector identity across accounts: `directory_entry_id` when set, else normalized `url` (lower-cased scheme+host, trailing `/` stripped).
- No token (claude.ai or MCP) is ever logged, returned by an API, or written outside the existing 0600 stores. Audit details carry names/keys/accounts only.
- Worker hosts never write shared stores (`fleet_role.is_worker()` → read-only). rocky mounts `~/.claude` and `~/.claude-accounts` from dobby (`docs/runbooks/rocky-session-host.md:27`), so no propagation code is needed.
- Lift is per connector, requires `confirm=true`, never bulk. Auto-copy never deletes and never signs in.
- Non-Anthropic accounts (`accounts.provider_of(name) != "anthropic"`) are excluded from inventory.
- Lint gate: `ruff check src/ server/`, `mypy server/ --ignore-missing-imports`, `pytest tests/`, `pytest server/tests/`; web: `npm run typecheck && npm run lint && npm run test && npm run build && npm run budget`.

## Review Focus

- One account's token is expired/lacks `user:mcp_servers` → that column shows `needs_relogin`, other accounts still render (Task 3 test `test_inventory_missing_scope_is_needs_relogin`).
- claude.ai changes the list response shape (missing `data`, unknown fields) → column `unknown`, no 500 (Task 3 test `test_inventory_malformed_response_is_unknown`).
- Lift login fails → the claude.ai copy stays enabled; the session is never left with neither copy (Task 5 test `test_dedupe_waits_for_lift_login`).
- An account's private real `skills/` dir from an interactive run → kept, not deleted, not linked, shown as `private_copy` (Task 1 test `test_private_skills_dir_is_kept`).
- Switch on but spike found no write endpoint → copy route returns 409 `not_supported`, UI falls back to "Open on claude.ai" (Task 6 test `test_copy_unsupported_is_409`).

---

### Task 1: Share `skills/` and `agents/` across account dirs

**Files:**
- Modify: `src/viberpit/configdir.py:32-56` (`SHARE_ALLOWLIST`, `SHARED_USER_DIRS`, comments)
- Modify: `tests/test_configdir_isolation.py` (the "agents must NOT be symlinked" cases at ~538 and ~600 switch to `tasks`/`sessions`; add new cases beside the output-styles block at ~449)

**Interfaces:**
- Produces: `SHARED_USER_DIRS == {"output-styles", "skills", "agents"}`; `configdir.private_user_dirs(name: str) -> set[str]` — names in `SHARED_USER_DIRS` the account dir holds as a real (non-link) dir. Task 4 uses it.

- [ ] **Step 1: Write failing tests** (run with `PYTHONPATH=$PWD/src`; see core.md shared-venv note)
  - `test_skills_dir_is_shared`: base has `skills/foo/SKILL.md` → after `reconcile_links`, `cfg/skills` is a symlink to `base/skills` and `foo/SKILL.md` readable through it.
  - `test_agents_dir_is_shared`: same for `agents/x.md`.
  - `test_private_skills_dir_is_kept`: cfg already has a real `skills/` with `mine/SKILL.md` → after reconcile it is still a real dir with that file; `private_user_dirs(name) == {"skills"}`.
  - `test_skills_not_linked_when_base_missing`: no `base/skills` → no `cfg/skills` entry.
  - Retarget the existing over-share tests from `agents` to `tasks` so they keep proving a non-allowlisted dir is not linked and a stale link is pruned.
- [ ] **Step 2: Run** `PYTHONPATH=$PWD/src <main>/.venv/bin/python -m pytest tests/test_configdir_isolation.py -q` → new tests FAIL.
- [ ] **Step 3: Implement**: add `"skills"`, `"agents"` to `SHARE_ALLOWLIST` and `SHARED_USER_DIRS`; add `private_user_dirs`; update the module comments (agents is now shared — remove it from the "stays isolated" list).
- [ ] **Step 4: Run** the same command → PASS; also `pytest server/tests/test_output_style.py server/tests/test_memory_cli_contract.py -q` → PASS.
- [ ] **Step 5: Commit** `feat(configdir): share skills/ and agents/ across account dirs`.

### Task 2: Spike — verify claude.ai write surface and connector naming

No product code. Throwaway scripts live in `/tmp`, never in the repo.

**Files:**
- Create: `docs/superpowers/specs/spikes/2026-11-29-claudeai-sync-spike.md`

**Interfaces:**
- Produces, as findings in the spike doc (Tasks 5–6 depend on them):
  1. `CLAUDEAI_DISABLE_NAME`: the exact string the CLI matches in `projects[cwd].disabledMcpServers` to turn off one claude.ai connector (expected `"claude.ai <display_name>"`; verify against the installed binary per memory "verify CLI behaviour from the installed binary", and by a real `claude -p` run with `/mcp` listing).
  2. Connector create: method, path, body for (a) a directory connector (`directory_entry_id`) and (b) a custom URL connector, using the CLI OAuth token; proven by creating then deleting a throwaway custom connector (e.g. `https://example.invalid/mcp` named `viberpit-spike`) on ONE account (the operator's primary). Record the response's connected/needs-auth field if any.
  3. Skills: whether claude.ai skills can be listed and uploaded with the CLI OAuth token (check `/api/claude_code/skills`, `/v1/skills`). Record yes/no with evidence.
  4. Whether the list response exposes a "connected / needs auth" state per entry (for the `needs_connect` cell).
- [ ] **Step 1:** Grep the installed binary (`~/.local/share/claude/versions/<latest>`) for `disabledMcpServers` handling of claude.ai connectors; record the name format.
- [ ] **Step 2:** Probe create endpoints read-first, then one create + delete on a single account. If no token-based write works, record "unsupported" and stop — do NOT try browser automation (owner rule).
- [ ] **Step 3:** Probe skills endpoints read-only.
- [ ] **Step 4:** Write the spike doc with the four findings and raw (token-redacted, account-redacted) evidence; commit `docs(spike): claude.ai sync write surface`.

**Gate:** if finding 2 is "unsupported", Task 6 ships only the 409 `not_supported` path and the switch stays dormant. If finding 3 is "unsupported", parity rows for claude.ai skills are omitted (local skills still show).

### Task 3: Connector inventory

**Files:**
- Create: `server/claudeai/__init__.py`, `server/claudeai/connectors.py`
- Test: `server/tests/test_claudeai_connectors.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class Connector: key: str; id: str; display_name: str; url: str | None; directory_entry_id: str | None; eligible: bool; enterprise_managed: bool; needs_connect: bool | None`
  - `@dataclass(frozen=True) class AccountConnectors: account: str; state: Literal["ok", "needs_relogin", "unknown"]; connectors: tuple[Connector, ...]; fetched_at: datetime`
  - `connector_key(entry: Mapping[str, Any]) -> str | None` — `"dir:<directory_entry_id>"` or `"url:<normalized url>"`; None when neither.
  - `async fetch_account_connectors(account: str, *, client: httpx.AsyncClient) -> AccountConnectors` — token from `read_credentials(paths.slot_path(account))`; scope check before the call; follows `page` cursor.
  - `async inventory(*, refresh: bool = False) -> list[AccountConnectors]` — every Anthropic account, in-memory cache, TTL 15 min; `refresh=True` bypasses.
- [ ] **Step 1: Write failing tests** with an `httpx.MockTransport`:
  - `test_connector_key_prefers_directory_id`, `test_connector_key_normalizes_url` (`HTTPS://HuggingFace.co/mcp/` → `url:https://huggingface.co/mcp`).
  - `test_inventory_parses_entries` using the 2026-11-29 sample fields (Gmail `url=https://gmailmcp.googleapis.com/mcp/v1`, `directory_entry_id=2701e52f-b826-4aaf-8b25-11f2a97c98b0`).
  - `test_inventory_missing_scope_is_needs_relogin`: token scopes lack `user:mcp_servers` → `state=="needs_relogin"`, no HTTP call made.
  - `test_inventory_401_is_needs_relogin`; `test_inventory_malformed_response_is_unknown` (body `{"oops":1}`); `test_inventory_follows_pagination`.
  - `test_inventory_skips_non_anthropic_accounts`; `test_token_never_in_repr_or_logs` (caplog contains no token substring).
- [ ] **Step 2:** Run `pytest server/tests/test_claudeai_connectors.py -q` → FAIL.
- [ ] **Step 3:** Implement. `needs_connect` comes from the field Task 2 finding 4 names, else None.
- [ ] **Step 4:** Run → PASS; `ruff` + `mypy server/claudeai`.
- [ ] **Step 5: Commit** `feat(claudeai): per-account connector inventory`.

### Task 4: Parity matrix + read route

**Files:**
- Create: `server/claudeai/parity.py`, `server/claudeai/lifted.py`
- Modify: `server/api/library.py` (add `GET /parity`)
- Test: `server/tests/test_claudeai_parity.py`

**Interfaces:**
- Consumes: Task 3 `inventory`, `Connector`; Task 1 `private_user_dirs`; `scan.list_mcp_servers()`.
- Produces:
  - `lifted.py`: store file `paths.store_dir() / "claudeai-lifted.json"` (0600 via `write_json_secure`); `@dataclass LiftRecord: key: str; server_name: str; login_ok: bool; lifted_at: str`; `load() -> dict[str, LiftRecord]`; `save(records: dict[str, LiftRecord]) -> None` (raises on worker).
  - `parity.py`: `CellState = Literal["present", "missing", "needs_connect", "not_eligible", "needs_relogin", "unknown", "private_copy"]`; `@dataclass ParityRow: kind: Literal["connector", "skill", "agent"]; key: str; label: str; identity: Literal["shared", "per_account"]; cells: dict[str, CellState]`; `build_parity(inv: list[AccountConnectors], lifted: dict[str, LiftRecord], shared_servers: list[str], private_dirs: dict[str, set[str]]) -> list[ParityRow]` (pure).
  - Route `GET /api/library/parity?refresh=bool` → `{"accounts": [str], "rows": [ParityRow as dict]}`.
- Rules (the spec's union rule): rows = union of connector keys across accounts; a connector lifted into shared `mcpServers` has `identity="shared"` and every cell `present` when `login_ok`; an account column whose inventory state ≠ ok shows that state in every connector cell; skill/agent rows show `present` per account unless that account is in `private_dirs` for the kind (`private_copy`). claude.ai uploaded skills get rows (kind `"claudeai_skill"`, same `CellState`, keyed by skill name) only if Task 2 finding 3 is "supported" — then add a `fetch_account_skills` beside `fetch_account_connectors` with the same state handling; otherwise omit them.
- [ ] **Step 1: Write failing tests**: `test_union_marks_missing`, `test_lifted_with_login_is_shared_present`, `test_lifted_without_login_stays_per_account`, `test_relogin_column_propagates`, `test_private_skills_cell`, `test_parity_route_shape` (TestClient, inventory monkeypatched at the module the route imports — see memory "frozen monkeypatch seam"), `test_lifted_save_refuses_on_worker`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS.
- [ ] **Step 5: Commit** `feat(claudeai): parity matrix and /library/parity`.

### Task 5: Lift + session dedupe

**Files:**
- Create: `server/claudeai/dedupe.py`
- Modify: `server/api/library.py` (add `POST /parity/connectors/{key}/lift`, `POST /parity/connectors/{key}/lift/login-ok`), `server/mcp_scope/apply.py:15` (`disabled_for_session` unions dedupe names)
- Test: `server/tests/test_claudeai_lift.py`, extend the existing `mcp_scope` apply tests

**Interfaces:**
- Consumes: Task 3 `Connector`, Task 4 `lifted.load/save`, `mutate.put_mcp_server(name, config)`, `record_audit`, Task 2 finding 1 (`CLAUDEAI_DISABLE_NAME` format).
- Produces:
  - `lift_server_name(display_name: str) -> str` — slug matching `valid_mcp_name`, suffixed `-2`, `-3` on collision with an existing shared server.
  - Lift route: body `{"confirm": true}` required (else 400 `confirm_required`); 404 unknown key; 409 when no account's entry has a `url`; writes `{"type": "http", "url": url}` via `put_mcp_server`, saves `LiftRecord(login_ok=False)`, audits `claudeai_connector_lifted {key, server_name}`; returns `{"server_name", "login_ok": false}`. The UI then runs the existing MCP auth flow for `server_name`.
  - `login-ok` route: flips `login_ok=True` only if the MCP status for `server_name` is authenticated (use the existing `mcp_health` status reader); else 409 `not_authenticated`.
  - `dedupe.disabled_claudeai_names() -> list[str]` — for each `LiftRecord` with `login_ok`, the `CLAUDEAI_DISABLE_NAME` of every display name that key has across accounts.
  - `disabled_for_session` returns `sorted(set(scope_result or []) | set(dedupe))`, and returns the dedupe list even when `mcp_scope_enabled` is false; returns None only when both are empty/None.
- [ ] **Step 1: Write failing tests**: `test_lift_requires_confirm`, `test_lift_writes_shared_server_and_audits` (audit detail has no url query/token), `test_lift_name_collision_suffix`, `test_login_ok_requires_authenticated_status`, `test_dedupe_waits_for_lift_login` (login_ok False → name absent from `disabled_for_session`), `test_dedupe_applies_with_scope_off`, `test_scope_and_dedupe_union`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run those plus the existing `mcp_scope` tests → PASS.
- [ ] **Step 5: Commit** `feat(claudeai): lift connectors into shared MCP with session dedupe`.

### Task 6: Experimental auto-copy

**Files:**
- Modify: `server/config.py:288` and `:756` (add `claudeai_sync_enabled`, alias `VIBERPIT_ENABLE_CLAUDEAI_SYNC`, default False — both settings classes, mirroring `enable_copilot`)
- Create: `server/claudeai/writer.py`
- Modify: `server/api/library.py` (add `POST /parity/connectors/{key}/copy`); `GET /api/config` payload gains `claudeaiSyncEnabled`
- Test: `server/tests/test_claudeai_copy.py`

**Interfaces:**
- Consumes: Task 2 finding 2 (create call), Task 3 `inventory`.
- Produces:
  - `async writer.add_connector(account: str, source: Connector, *, client: httpx.AsyncClient) -> Literal["added", "already_present"]`; raises `WriteUnsupported` when the spike recorded no write path, `WriteFailed(message)` otherwise.
  - Copy route: body `{"accounts": [str], "confirm": true}`; 403 `sync_disabled` when switch off; 409 `not_supported` on `WriteUnsupported`; per-account result list `[{account, result | error}]`; audits `claudeai_connector_copied {key, account, result}` per account; invalidates the inventory cache.
- [ ] **Step 1: Write failing tests**: `test_copy_off_by_default_is_403`, `test_copy_unsupported_is_409`, `test_copy_partial_failure_reports_per_account`, `test_copy_never_deletes` (MockTransport asserts no DELETE), `test_copy_already_present_is_noop`, `test_config_exposes_flag`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement from the spike's recorded request. **Step 4:** Run → PASS.
- [ ] **Step 5: Commit** `feat(claudeai): experimental connector auto-copy behind VIBERPIT_ENABLE_CLAUDEAI_SYNC`.

### Task 7: Parity section in Settings

**Files:**
- Create: `web/src/features/settings/sections/AccountParitySection.tsx`, `AccountParitySection.test.tsx`
- Modify: `web/src/api/hooks.ts` (hooks `useAccountParity(refresh?)`, `useLiftConnector()`, `useConfirmLiftLogin()`, `useCopyConnector()`), the types module that defines `LibraryMcpServer` (`ParityRow`, `CellState`), the Settings section registry that lists `McpSection`.

**Interfaces:**
- Consumes: Task 4/5/6 routes and shapes.
- Layout: rows = items grouped by kind (Connectors, Skills, Agents); columns = accounts; each cell an icon + text label (WCAG: state never by color alone). Row action for a per-account connector: "Use in all sessions" → confirm dialog with copy *"Every session on every account will use one sign-in for {label}. Accounts connected to a different {label} account will lose that access in ViberPit sessions."* → then reuse `McpAuthFlow` for the new server → on success call login-ok. Missing cell: "Add" when `claudeaiSyncEnabled`, else link "Open on claude.ai" (`https://claude.ai/settings/connectors`). A Refresh button calls `refresh=true`.
- [ ] **Step 1: Write failing tests**: renders accounts × rows from a mocked hook; `needs_relogin` column label; lift shows the confirm copy verbatim and calls the mutation only after confirm; "Add" hidden when flag off and link shown instead; per-account copy errors surface on the row.
- [ ] **Step 2:** `(cd web && npx vitest run src/features/settings/sections/AccountParitySection.test.tsx)` → FAIL.
- [ ] **Step 3:** Implement. Grep `web/e2e` for any strings you change (e2e is not a required check).
- [ ] **Step 4:** Full web gate: `(cd web && npm run typecheck && npm run lint && npm run test && npm run build && npm run budget)` → all green (full `npm run test`, since adding hooks breaks files that mock `@/api/hooks`).
- [ ] **Step 5: Commit** `feat(web): account parity section`.

### Task 8: Feature doc and final gate

**Files:**
- Create: `docs/product/features/account-parity.md` (frontmatter like `config-library-snapshots.md`; state `live`; ToS caveat for auto-copy, mirroring `copilot-account-support.md`)
- Modify: `deploy/README.md` env table (add `VIBERPIT_ENABLE_CLAUDEAI_SYNC`)

- [ ] **Step 1:** Write the doc: what is shared, lift identity warning, auto-copy caveat and switch, rocky inherits via mounts.
- [ ] **Step 2:** Full server gate in the background, tee'd: `env -u VIBERPIT_DAEMON_ROLE -u VIBERPIT_TAILNET_ALLOWLIST VIBERPIT_DEV=1 pytest server/tests/ -n 4 2>&1 | tee /tmp/parity-server-suite.log`, plus `ruff check src/ server/`, `mypy server/ --ignore-missing-imports`, `pytest tests/` → all green (compare any red against a detached `origin/master` run before calling it pre-existing).
- [ ] **Step 3:** `python scripts/brand_ratchet.py` → green.
- [ ] **Step 4: Commit** `docs: account parity feature doc`, then open the PR (`Refs` the spec; ready, `--squash --auto`).
