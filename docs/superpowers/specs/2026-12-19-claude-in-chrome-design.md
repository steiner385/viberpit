# Claude in Chrome for ViberPit sessions — design

Status: draft for owner review · 2026-12-19

## Intent

The owner wants ViberPit coding sessions to drive their real Chrome through the Claude for Chrome
extension, the way Claude Desktop does: real tabs, real logins, visible to them. The browser may be
on any of their machines and signed into **any** of their ViberPit accounts — not necessarily the
account a session happens to be running on. A browser the owner picks once (the *preferred
browser*) is used silently when it is online; when it is not, the session asks the owner which
connected browser to use.

## What exists today (verified 2026-12-19 against `claude` 2.1.339)

- `claude --chrome` turns on Claude in Chrome. It reaches the extension through Anthropic's cloud
  bridge (`wss://bridge.claudeusercontent.com`), not only the local native-messaging socket, so the
  browser can be on any machine. The bridge only reaches extensions signed into **the same claude.ai
  account** as the CLI (`tengu_chrome_bridge_account_mismatch`; error text: "logged into the Claude
  browser extension with the same claude.ai account as Claude Code").
- The Claude-in-Chrome MCP server exposes `list_connected_browsers`, `select_browser(deviceId)` and
  `switch_browser` alongside the browser tools (`navigate`, `read_page`, `computer`, `form_input`,
  `tabs_*`, …). Its built-in instructions already make the agent ask the user (via the ask-user tool)
  when several browsers are connected, and never pick one itself.
- `claude --claude-in-chrome-mcp` runs that MCP server standalone over stdio. Under an account's
  `CLAUDE_CONFIG_DIR` it answers `tools/call list_connected_browsers` with **no model call**. Probe
  results on 2026-12-19:
  - `tonystein85_gmail.com` → 3 browsers: `{deviceId, name: "Browser 1|2|3", osPlatform:
    "Windows"|"Linux", connectedAt (ms epoch), isLocal}`.
  - `tony_cairnea.com` → `[]` (bridge up, no browser). Its **first** probe raced and returned the
    "Browser extension is not connected" text instead — the probe needs a retry.
  - Every other account → "not connected".
  - Names are generic ("Browser 1"), so a browser must be identified by `deviceId`, and the owner
    needs platform + account + connected-since to tell them apart.
- ViberPit already passes CLI flags via `ClaudeAgentOptions.extra_args`
  (`server/sessions/claude_sdk_factory.py:real_sdk_factory`), already surfaces `AskUserQuestion` as
  a card, and already moves a session between accounts with
  `SessionOrchestrator.switch_account_manual()` (resume on the new account, then pin it).

## Goals

1. Every **interactive** Claude session on a claude.ai (OAuth) account starts with Claude in Chrome
   available. Interactive = started by the owner from the UI (`sessions.origin IS NULL`).
   Automations, Backlog Runner, pipeline runs and dispatched sub-sessions (any non-null `origin`)
   get neither `--chrome` nor `use_browser` (owner decision).
2. ViberPit knows, per account, which browsers are connected right now (a *browser directory*).
3. The owner picks one preferred browser in Settings.
4. When a session needs a browser: preferred online → use it with no question; preferred offline →
   ask the owner to pick among every connected browser across all accounts; none → say so.
5. If the chosen browser is on another account, ViberPit moves the session to that account.

## Non-goals

- Copilot / API-key / Codex sessions: the bridge needs a claude.ai sign-in. They get no `--chrome`.
- Re-implementing or relaying the browser tools (rejected approach 2 below).
- Local-socket forwarding between hosts — the cloud bridge makes it unnecessary.
- Managing the extension itself (install, sign-in, site permissions) — that stays in Chrome.

## Anti-goals (failure even if it "works")

- A session silently acting in a browser the owner did not choose (e.g. a Windows machine someone
  else is sitting at). Only the preferred browser is ever used without asking.
- Usage-based rotation silently moving a browser-using session to an account that cannot see its
  browser, breaking it mid-task.
- Any change to the `claude` binary, or a copy of its tool schemas inside ViberPit (constitution I/VI).

## Constraints

- Constitution I: `--claude-in-chrome-mcp` is undocumented → gated behind a flag and verified at
  startup (probe must list `list_connected_browsers`); on failure the feature disables itself and
  says why in health, it does not half-work.
- Constitution II: each probe runs under exactly one account's `CLAUDE_CONFIG_DIR`, from the host
  that holds the account store (the primary). Never read one account's token to act as another.
- The coding overlay stays exactly `{"mcp_servers": …}` (core.md § Session tool surface): guidance
  for the agent goes in the new session tool's description, not a system prompt.
- Switching accounts restarts the CLI process; a tool call cannot survive its own process restart.

## Approaches (owner picked 1)

1. **Enable `--chrome` everywhere and route by account** — *picked*. Only vendor-supported surfaces;
   cross-account reach comes from moving the session. Cost: an account switch restarts the CLI and
   pins the session against usage rotation.
2. **Relay** — one helper `claude --chrome` per signed-in account, its tools re-exposed to every
   session. No account switch, but ViberPit would mirror and maintain the vendor's whole browser
   toolset; fragile across CLI updates and close to the "don't patch the vendor" line.
3. **Just `--chrome`** — smallest, but no cross-account reach, which the owner asked for.

Owner also picked: "primary" means **one chosen browser** (by `deviceId`), not an account.

## Design

### 1. Turn it on

- `real_sdk_factory` adds `extra_args["chrome"] = None` for interactive Claude sessions whose
  account is a claude.ai OAuth account, when `VIBERPIT_ENABLE_CLAUDE_IN_CHROME` is true (default **false** until
  the owner flips it on; then true). Merged with existing fork/rewind `extra_args`, never replacing.
- Helper calls (`helper_call.py`, suggester, summarizer) never get `--chrome`.

### 2. Browser directory (`server/browsers/`)

- `probe_account(account) -> list[Browser] | ProbeError`: spawns `claude --claude-in-chrome-mcp`
  with that account's `CLAUDE_CONFIG_DIR`, `initialize` → `tools/list` (assert
  `list_connected_browsers` present) → `tools/call list_connected_browsers`, parses the JSON text.
  The "not connected" text is a valid empty answer, not an error. Retry once after ~2 s when the
  first answer is "not connected" (observed race). Hard timeout ~30 s; process reaped with
  `cancel_and_reap`.
- `BrowserDirectory`, one per daemon (the `probe_mcp` precedent: orchestrator method + RPC): probes
  all ready claude.ai accounts **on demand**, cached 60 s, with bounded concurrency (2); a forced
  refresh is debounced to 10 s. The bridge is cloud-side, so any host's probe gives the same answer
  and the fleet routes the call to one host. Held in memory — no new table (state is seconds-fresh
  and rebuildable). (Revised during planning from a 5-minute background loop: nothing reads the
  directory except `use_browser` and the Settings section, both of which can ask on demand.)
- `Browser = {device_id, name, os_platform, connected_at, account}`. `isLocal` is ignored: it is
  relative to the probing host, not the session's.
- API: `GET /api/browsers` (directory + preferred), `POST /api/browsers/refresh`. Same auth as other
  settings endpoints.

### 3. Preferred browser

- `AppSettings` gains nullable `preferred_browser_device_id`, `preferred_browser_account`,
  `preferred_browser_label` (owner-editable nickname, e.g. "dobby Chrome", since the extension's
  own names are "Browser N"). Nullable → picked up by reconcile; Alembic revision added anyway.
- Settings → "Browser" card: lists every connected browser grouped by account (nickname or name,
  platform, connected since), a "Use as preferred" action, nickname edit, refresh, and an empty
  state that links to claude.ai/chrome. Shows "Preferred browser offline" when it is.

### 4. Session tool `use_browser(device_id?)`

Added to the session tool surface (`server/sessions/tools/`, `ToolSpec` + handler + eval case). Its
description tells the agent: call this before the first browser action, and again if a browser tool
reports the extension is not connected. Handler logic (business logic lives in an endpoint the
handler calls, per the tool rule):

1. Refresh the directory (on-demand, debounced ~10 s).
2. If `device_id` is given, target it; else if the preferred browser is online, target it; else:
   - no browsers anywhere → return "No browser is connected; ask the user to open Chrome with the
     Claude extension signed in to one of their accounts."
   - otherwise return the candidate list (label, platform, account, connected since, device_id) and
     instruct: ask the user with AskUserQuestion, one option per browser, then call
     `use_browser(device_id=<choice>)`. (Reuses the existing question card — no new UI.)
3. With a target: if its account is the session's account → return "call
   `select_browser(<device_id>)`, then proceed". Otherwise → schedule a switch: return "Switching
   this session to account X so it can reach <label>; end your turn now — you will be resumed with
   browser access", and when the turn ends the orchestrator runs `switch_account_manual(session,
   X)` and sends a continue prompt naming the device_id to select. (Switch-after-turn because the
   CLI restart would kill the in-flight tool call.)
4. `switch_account_manual` pins the session, which is wanted: usage rotation must not move it off
   the browser's account. The pin stays for the session's life; the owner can unpin as today.

### 5. Observability

- The Settings Browser section shows feature on/off, last probe time, browsers per account and
  per-account probe errors (from `GET /api/browsers`).
- Audit `browser.use` with `{session, device_id, account, switched: bool, asked: bool}`.

## Decided by the owner

- Approach 1 (route by account).
- Primary = one chosen browser; use silently when online, otherwise ask which one.
- Interactive sessions only; unattended sessions get no browser tools.

## My calls (owner may override)

- Default the flag off until the owner turns it on; claude.ai OAuth accounts only.
- In-memory directory, probed on demand with a 60 s cache.
- Owner-editable nickname for browsers (extension names are generic).
- Switch-after-turn with an automatic continue prompt.
- Pin persists after a browser-driven switch.
- Browser tools follow the session's existing permission mode (no extra gate).
- Account switch guards: never auto-switch a session the owner pinned, or when the target account
  is limited/disabled/ineligible for the engine, or when the switch would start a new conversation
  (`rotated_new_thread`). In those cases `use_browser` falls back to the "ask the user" list with
  the blocked browser marked and the reason given.
- Concurrent use: two sessions may share one browser. The extension already gives each CLI
  session its own tab group (`tabs_context_mcp` "current group"), so no ownership state is added.
- The assistant drawer is out of scope: its tool surface is fixed (core.md § AI assistant).

## Left to the builder

- Confirm the `origin` value(s) a UI-started session carries (expected NULL) and gate on one
  shared predicate, not a second list of origins.

- Module layout inside `server/browsers/`, probe process plumbing, test doubles for the probe.
- Exact debounce/timeout numbers within the ranges above.
- How the continue prompt is injected (reuse the existing queued-prompt path).
- Settings card layout within the existing Settings page conventions.

## Risks / unknowns to verify early

- Whether `deviceId` is stable across Chrome restarts. If not, the preferred browser needs a
  fallback match (account + platform + nickname) — verify in the first task.
- Whether `--chrome` under the Agent SDK (stream-json) loads the tools the same way as interactive.
- Bridge behaviour when two CLI processes on the same account select different browsers.
