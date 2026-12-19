# Claude in Chrome for sessions — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Interactive Claude sessions can drive the owner's Chrome through the Claude extension's cloud
bridge, using the owner's preferred browser when it is online, asking otherwise, and moving the
session to whichever ViberPit account the chosen browser is signed into.

**Architecture:** `--chrome` is added to eligible session spawns. A per-daemon `BrowserDirectory`
probes each Anthropic account with `claude --claude-in-chrome-mcp` → `list_connected_browsers` (no
model call), cached 60 s. A pure resolver decides select / switch / ask / none; a new `use_browser`
session tool returns that decision, and an account switch is applied after the turn (status-pump
consumer, the `_maybe_handle_model_request` precedent) followed by a continue prompt. Settings gets a
Browser section backed by `GET/POST/PUT /api/browsers…`.

**Tech Stack:** Python 3 / FastAPI / SQLAlchemy / asyncio subprocess (MCP stdio JSON-RPC); React +
TS + React Query; pytest, vitest.

**Spec:** `docs/superpowers/specs/2026-12-19-claude-in-chrome-design.md`

## Global Constraints

- Kill switch / gate: `VIBERPIT_ENABLE_CLAUDE_IN_CHROME` (default **false**). Off → no `--chrome`, no
  `use_browser`, `/api/browsers` reports `enabled: false`.
- Eligible session = flag on AND engine Claude AND account provider `anthropic`
  (`account_registry.PROVIDER_ANTHROPIC`) AND `origin IS NULL` (UI-started) AND kind is a coding
  session (not `assistant`). ONE predicate, `server/browsers/policy.py:browser_eligible`, read by both
  the spawn flag and the tool mount.
- Never patch the `claude` binary or copy its tool schemas (constitution I/VI).
- Each probe runs under exactly one account's credentials via `helper_env(cfg_dir, account)` (the
  scratch mirror, `server/sessions/account_auth.py`) — never the real cfg dir (constitution II, the
  `server/mcp_health/probe.py` precedent).
- Coding overlay stays exactly `{"mcp_servers": …}`; agent guidance lives in the tool description.
- New `AppSettings` columns nullable + an Alembic revision chained off the newest one.
- Teardown of the probe subprocess uses `server/aio.py:cancel_and_reap`; DB times via `db_utc_now()`.
- Probe: hard timeout 30 s; one retry after 2 s when the first answer is "not connected"; at most 2
  concurrent probes; directory cache TTL 60 s (refresh=True bypasses, debounced to 10 s).
- The "not connected" text is an empty answer, not an error. `isLocal` is ignored.
- Commit messages via `-F` file (the prod-deploy Bash hook); trailer
  `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. Preferred browser drops off the bridge between `use_browser` and the after-turn switch → after the
   switch, the continue prompt must tell the session to call `use_browser` again, never to
   `select_browser` a device that is no longer listed (Task 5 test).
2. CLI update removes `--claude-in-chrome-mcp` or `list_connected_browsers`, or `claude` is missing →
   probe reports `error="unsupported: …"`, `use_browser` returns that reason promptly, sessions still
   launch (Task 2 + Task 5 tests).
3. Two `use_browser` calls in one turn naming different accounts → only the last pending switch is
   applied, exactly once (Task 5 test).
4. Respawn paths (daemon restart, resume, `/clear`, fork) re-evaluate eligibility: an eligible session
   keeps `--chrome`, an automation never gains it, and existing `extra_args` (fork, replay) survive the
   merge (Task 3 test).
5. Preferred browser's account disabled or removed → treated as offline (ask path), and the Settings
   section shows "offline" rather than erroring (Task 4 + Task 6 tests).

---

### Task 1: Verify vendor behaviour (spike, gate for the rest)

**Files:**
- Create: `docs/superpowers/spikes/2026-12-19-claude-in-chrome-verification.md`
- Create (throwaway, not committed): `/tmp/cic_sdk_spike.py`

**Interfaces:**
- Produces: written answers later tasks rely on — (a) does `--chrome` via `ClaudeAgentOptions.extra_args={"chrome": None}`
  expose `mcp__claude-in-chrome__*` tools in the SDK `init` message; (b) does a setup-token launch
  (`CLAUDE_CODE_OAUTH_TOKEN`, launch kind `setup`) reach the bridge or fail with an auth error;
  (c) exact "not connected" text prefix to match; (d) `deviceId` stability across a Chrome restart.

- [ ] **Step 1:** Using the main checkout venv (`/home/tony/GitHub/viberpit/.venv/bin/python`), run a minimal
  `claude_agent_sdk` client on `tonystein85_gmail.com`'s cfg dir with `extra_args={"chrome": None}`, read
  the `init` system message, record the tool names. Send no prompt.
- [ ] **Step 2:** Probe `list_connected_browsers` via `claude --claude-in-chrome-mcp` (the protocol in the
  spec § What exists today) once with the cfg dir and once with a setup-token env if any account has one
  (`oauth_launch_env` kind `setup`); record results. Currently every account launches `cfg`.
- [ ] **Step 3:** Record the deviceId check as a MANUAL owner step (restart Chrome on one machine, re-probe,
  compare) — do not block on it. If (d) turns out unstable, Task 4's preferred lookup falls back to
  `(account, os_platform, label)`; note it in the spike.
- [ ] **Step 4:** Write the spike doc with each answer and the command that produced it. If (a) fails,
  STOP and hand back — the approach needs revisiting.
- [ ] **Step 5:** Commit the spike doc.

### Task 2: Probe + directory (`server/browsers/`)

**Files:**
- Create: `server/browsers/__init__.py`, `server/browsers/probe.py`, `server/browsers/directory.py`
- Test: `server/tests/test_browsers_probe.py`, `server/tests/test_browsers_directory.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class Browser: device_id: str; name: str; os_platform: str; connected_at_ms: int; account: str`
    with `to_json() -> dict` (camelCase keys `deviceId, name, osPlatform, connectedAt, account`).
  - `@dataclass(frozen=True) class ProbeResult: account: str; browsers: tuple[Browser, ...]; error: str | None`
  - `parse_list_result(account: str, text: str) -> tuple[Browser, ...] | None` — `None` means "not connected".
  - `async def probe_account(account: str, *, spawn: Callable[..., Awaitable[Any]] | None = None, timeout_s: float = 30.0, retry_delay_s: float = 2.0) -> ProbeResult`
  - `class BrowserDirectory: async def snapshot(self, *, refresh: bool = False) -> DirectorySnapshot`
  - `@dataclass(frozen=True) class DirectorySnapshot: probed_at: datetime | None; results: dict[str, ProbeResult]` with `browsers() -> list[Browser]` (all accounts, sorted by account then connected_at) and `find(device_id: str) -> Browser | None`.
  - `def get_directory() -> BrowserDirectory` (process singleton).

- [ ] **Step 1: Write failing tests**
  - `test_parse_list_result_reads_devices`: the JSON array from the spec → 3 `Browser`s with `account` set.
  - `test_parse_not_connected_is_none`: text starting "Browser extension is not connected" → `None`.
  - `test_probe_retries_once_on_not_connected`: fake spawn answering not-connected then `[]` → `ProbeResult(browsers=(), error=None)`, spawn called twice.
  - `test_probe_unsupported_when_tool_missing`: fake `tools/list` without `list_connected_browsers` → `error` startswith `"unsupported"`.
  - `test_probe_timeout_reaps_process`: fake that never answers, `timeout_s=0.2` → `error == "timeout"` and the fake process was killed.
  - `test_probe_uses_helper_env_not_real_cfg`: the env handed to spawn has `CLAUDE_CONFIG_DIR` != `paths.account_cfg_dir(account)`.
  - `test_directory_caches_for_60s` / `test_directory_refresh_debounced_10s` (inject a clock).
  - `test_directory_probes_only_anthropic_ready_accounts`: reuse `mcp_health.probe.select_accounts`-style selection (`accounts._anthropic_account_names` + `is_account_helper_ready`); a copilot account is never probed.
- [ ] **Step 2:** Run `pytest server/tests/test_browsers_probe.py server/tests/test_browsers_directory.py -v` → FAIL (module missing).
- [ ] **Step 3:** Implement. `probe_account` spawns `claude --claude-in-chrome-mcp` with
  `helper_env(str(cfg_dir), account)` via `asyncio.create_subprocess_exec`, speaks newline-delimited
  JSON-RPC: `initialize` (protocolVersion `2025-06-18`) → `notifications/initialized` → `tools/list` →
  `tools/call list_connected_browsers {}`. Concurrency via a per-loop semaphore of 2 (copy
  `mcp_health/probe.py:_global_sem`). Store I/O through `account_store_io`.
- [ ] **Step 4:** Run the same tests → PASS. Run `ruff check server/browsers` and `mypy server/browsers --ignore-missing-imports`.
- [ ] **Step 5:** Commit.

### Task 3: Flag, eligibility predicate, settings columns, `--chrome` on spawn

**Files:**
- Create: `server/browsers/policy.py`
- Modify: `server/config.py` (setting `claude_in_chrome_enabled` ← `VIBERPIT_ENABLE_CLAUDE_IN_CHROME`, default False)
- Modify: `server/db/models.py:AppSettings` — `preferred_browser_device_id`, `preferred_browser_account`, `preferred_browser_label` (all `String`, nullable)
- Create: `server/db/migrations/versions/<rev>_preferred_browser.py` (down_revision = newest existing)
- Modify: `server/sessions/orchestrator.py` spawn `_factory` (≈ lines 3330–3337, beside the rewind `extra_args` merge)
- Test: `server/tests/test_browsers_policy.py`, `server/tests/test_orchestrator_chrome_flag.py`

**Interfaces:**
- Produces: `def browser_eligible(rec: SessionRecord, *, enabled: bool | None = None) -> bool` (reads the
  flag from `get_settings()` when `enabled` is None; provider via `accounts.provider_of`, treating
  `UnknownAccountError` as ineligible).

- [ ] **Step 1: Write failing tests**
  - policy: eligible for `origin=None, kind=None|"coding", engine=claude, provider=anthropic, flag on`; ineligible for each of: flag off, `origin="backlog-runner"`, `origin="<automation-id>"`, a dispatched child (`parent_session_id` set and non-null origin), `kind="assistant"`, Codex engine, copilot provider, unknown account.
  - spawn: an eligible session's factory kwargs contain `extra_args["chrome"] is None`; with a fork request `extra_args={"resume-session-at": "x"}` and rewind on, the result has all three keys; an automation session has no `"chrome"` key; a helper call (`helper_call.py`) never gets it.
- [ ] **Step 2:** Run the two test files → FAIL.
- [ ] **Step 3:** Implement the predicate, setting, columns, migration, and the spawn merge (only when `"extra_args" in declared`).
- [ ] **Step 4:** Run the two files, then `pytest server/tests/test_postgres_compat.py server/tests/test_schema_reconcile_coverage.py -v` → PASS.
- [ ] **Step 5:** Commit.

### Task 4: Orchestrator + RPC + HTTP API

**Files:**
- Modify: `server/sessions/orchestrator.py` (add `list_browsers`, near `probe_mcp` ≈ line 26579)
- Modify: `server/sessions/facade.py`, `server/sessions/remote.py`, `server/ipc/orchestrator_rpc.py` (allowlist, beside `"probe_mcp"` line 340), `server/sessions/fleet_orchestrator.py`
- Create: `server/api/browsers.py`; register it where the other routers are registered in `server/app.py`
- Test: `server/tests/test_api_browsers.py`

**Interfaces:**
- Consumes: Task 2 `get_directory().snapshot(...)`, Task 3 columns.
- Produces:
  - `async def list_browsers(self, refresh: bool = False) -> dict` returning
    `{"enabled": bool, "probedAt": iso|None, "browsers": [Browser.to_json()], "errors": {account: str}, "preferred": {"deviceId", "account", "label", "online": bool} | None}`.
  - Fleet: route `list_browsers` to the LOCAL/primary host only (not merged — the bridge is cloud-side, one probe suffices).
  - HTTP: `GET /api/browsers?refresh=0|1` → the dict above; `PUT /api/browsers/preferred` body `{deviceId, account, label?}` (rejects a deviceId not in the current snapshot with 400); `DELETE /api/browsers/preferred` clears all three columns. Same auth dependency as `server/api/settings.py`.

- [ ] **Step 1: Write failing tests** (fake directory injected): GET shape; `enabled:false` short-circuits without probing; PUT stores columns and GET then reports `online:true`; PUT unknown deviceId → 400; preferred whose account is disabled → `online:false`; DELETE clears; unauthenticated → 401 (pin `VIBERPIT_TAILNET_ALLOWLIST` per test).
- [ ] **Step 2:** `pytest server/tests/test_api_browsers.py -v` → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Tests → PASS.
- [ ] **Step 5:** Commit.

### Task 5: Resolver + `use_browser` tool + after-turn switch

**Files:**
- Create: `server/browsers/resolve.py`
- Modify: `server/sessions/tools/registry.py` (ToolSpec + `mounted_names(..., browser: bool = False)`), `server/sessions/tools/context.py` (`browser_tools: bool = False`, `use_browser: Callable[[str | None], Awaitable[dict]] | None = None`), `server/sessions/tools/tools.py` (handler + `by_name`), `server/sessions/tools/instruction.py` (one-line entry), `server/sessions/orchestrator.py` (`_setup_session_overlay` wiring, `use_browser_for_session`, `_maybe_apply_browser_switch` called beside `_maybe_handle_model_request` at ≈ line 9194)
- Modify: `docs/superpowers/evals/session-tools/cases.jsonl` (cases below)
- Test: `server/tests/test_browsers_resolve.py`, `server/tests/test_session_tool_use_browser.py`, `server/tests/test_orchestrator_browser_switch.py`

**Interfaces:**
- Consumes: Tasks 2–4.
- Produces:
  - `@dataclass(frozen=True) class Resolution: kind: Literal["select", "switch", "ask", "none", "error"]; target: Browser | None; candidates: tuple[tuple[Browser, str | None], ...]; message: str`
  - `def resolve_target(*, browsers: list[Browser], preferred_device_id: str | None, requested_device_id: str | None, session_account: str, switch_block: Callable[[str], str | None], error: str | None = None) -> Resolution`
    — `switch_block(account)` returns a human reason ("pinned to another account", "account at its usage limit", "account disabled", "account can't run this session") or None.
  - `ToolSpec("use_browser", ToolClass.SIGNAL, "Choose a browser for Claude in Chrome")`; mounted iff `signalling_tools and browser`.
  - `async def use_browser_for_session(self, session_id: str, device_id: str | None, *, identity: str) -> dict` — the handler's ONE call; returns `{"kind", "message", "deviceId"?, "account"?, "candidates"?}`.

Resolver rules (spec §4): requested id wins, else preferred if online, else ask (or `none` when the
list is empty). Target on the session's account → `select`. Target elsewhere → `switch` unless
`switch_block` gives a reason → then `ask`, with that browser listed and its reason attached. The
preferred browser is the only one ever used without asking; a requested id came from the user's
answer.

Messages (exact copy):
- select: `Call select_browser with deviceId "<id>", then continue.`
- switch: `Switching this session to account <account> so it can reach <label>. End your turn now; you will be resumed with browser access.`
- ask: `Ask the user with AskUserQuestion which browser to use: one option per candidate below (label, platform, account, connected since), then call use_browser with the chosen deviceId.`
- none: `No browser is connected. Ask the user to open Chrome with the Claude extension signed in to one of their accounts.`
- continue prompt after a switch: `<browser-ready>You are now on account <account>. Call use_browser again to select the browser, then continue the task.</browser-ready>`

- [ ] **Step 1: Write failing resolver tests** — one per rule above, plus: preferred offline + 2 online → `ask` listing both; preferred on other account but `switch_block` → `ask` with the reason on that candidate; probe error → `kind="error"` carrying it; empty → `none`.
- [ ] **Step 2: Write failing tool/orchestrator tests**
  - tool mounted only when `browser_eligible` (reuse Task 3 predicate in `_setup_session_overlay`); absent for an automation.
  - `switch` records a pending switch; the status pump's idle status runs `switch_account_manual(session, account)` once, then `send_prompt(session, <browser-ready…>)`.
  - Two `use_browser` calls in one turn → only the last pending switch applied, once.
  - A `rotated_new_thread` or `failed` result from `switch_account_manual` → no `<browser-ready>` prompt; instead a prompt saying the switch did not happen and to ask the user.
  - Audit `browser.use` with `{device_id, account, switched, asked}`.
- [ ] **Step 3:** Run the three files → FAIL.
- [ ] **Step 4:** Implement. `switch_block` derives from `rec.account_pinned`, the ledger status/enabled flag for the target, and the engine check `switch_account_manual` already performs (extract that check into a reusable function rather than duplicating it). If no existing predicate can tell in advance that a switch would start a new thread, rely on the post-switch result test above.
- [ ] **Step 5:** Add eval cases to `cases.jsonl`: "preferred online → calls select_browser, no question"; "ask → one AskUserQuestion option per candidate"; "switch → ends turn". Run `python scripts/run_evals.py --suite session-tools` if the runner supports a suite filter, else note it for CI.
- [ ] **Step 6:** Tests → PASS; then commit.

### Task 6: Settings → Browser section

**Files:**
- Create: `web/src/api/browsers.ts` (`useBrowsers(refresh?)`, `useRefreshBrowsers()`, `useSetPreferredBrowser()`, `useClearPreferredBrowser()`)
- Create: `web/src/features/settings/sections/BrowserSection.tsx`, `BrowserSection.test.tsx`
- Modify: `web/src/features/settings/settingsMeta.ts` (entry `{ id: 'browser', group: 'sessions', label: 'Browser', description: 'Which Chrome sessions use through the Claude extension, across your accounts.', keywords: ['chrome', 'extension', 'claude in chrome'] }`), `web/src/features/settings/settingsDefs.ts` (icon + `scope: 'server'` + component)

**Interfaces:**
- Consumes: Task 4 HTTP API.

- [ ] **Step 1: Write failing tests:** disabled state ("Claude in Chrome is off on this server"); empty state linking `https://claude.ai/chrome`; list grouped by account showing name/label, platform, "connected <relative time>"; "Use as preferred" calls PUT; preferred row shows a badge and an editable label; preferred offline shows "Preferred browser offline"; Refresh calls `?refresh=1`.
- [ ] **Step 2:** `(cd web && npx vitest run src/features/settings/sections/BrowserSection.test.tsx)` → FAIL.
- [ ] **Step 3:** Implement, following `DisplayLinksSection.tsx` conventions (`@/ui/Button`, `@/ui/Field`, `formatEventTime`).
- [ ] **Step 4:** `(cd web && npm run typecheck && npm run lint && npm run test && npm run build)` → all green (full `npm run test`, not just this file).
- [ ] **Step 5:** Commit.

### Task 7: Docs + full gate

**Files:**
- Create: `docs/product/features/claude-in-chrome.md` (what it does, the flag, eligibility, how to pick a browser, the account-switch behaviour and pin, limits: interactive only, claude.ai accounts only)
- Modify: `.agents/instructions/core.md` — a 3–4 line "Claude in Chrome" section pointing at the feature doc and naming `browser_eligible` as THE predicate.

- [ ] **Step 1:** Write the docs.
- [ ] **Step 2:** Run the four-step gate with output tee'd: `ruff check src/ server/`; `mypy server/ --ignore-missing-imports`; `pytest tests/`; `env -u VIBERPIT_DAEMON_ROLE -u VIBERPIT_TAILNET_ALLOWLIST VIBERPIT_DEV=1 pytest server/tests/ -n auto --dist loadfile --timeout=300 2>&1 | tee /tmp/cic-server-tests.log` (background; unset `VIBERPIT_SESSIOND_*` too) → all green.
- [ ] **Step 3:** Commit, push, open PR (`Fixes`/`Refs` as applicable), mark ready, `gh pr merge <#> --squash --auto`.
