---
slug: claude-in-chrome
parent: operator-experience
title: Claude in Chrome
state: live
links:
  specs:
    - docs/superpowers/specs/2026-12-19-claude-in-chrome-design.md
    - docs/superpowers/spikes/2026-12-19-claude-in-chrome-verification.md
  code:
    - server/browsers/policy.py
    - server/browsers/probe.py
    - server/browsers/directory.py
    - server/browsers/resolve.py
    - server/api/browsers.py
    - server/sessions/tools/tools.py
    - server/sessions/tools/registry.py
    - server/sessions/permissions.py
    - web/src/features/settings/sections/BrowserSection.tsx
---

# Claude in Chrome

Let a human-launched Claude session drive the owner's real, logged-in Chrome through the Claude browser extension, even when that browser is signed into a different account than the session.

**Problem** — The extension binds a Chrome profile to one claude.ai account. With several accounts in rotation, the browser a user wants may belong to an account the session is not on.

**Desired outcome** — A session calls `use_browser`; ViberPit finds the right browser across all accounts, and moves the session to that browser's account when needed (with the user's approval unless the browser is their preferred one).

**Non-goals** — Automation-driven or dispatched sessions, non-Claude engines, and non-claude.ai accounts never get a browser.

**Notes** —
- **Flag** — `VIBERPIT_ENABLE_CLAUDE_IN_CHROME` (default **off**). Off means no spawn flag, no tools, `PUT /api/browsers/preferred` returns 409 and Settings → Browser shows "off on this server". Set it on the edge **and** on every session daemon, worker hosts included: each daemon reads it for eligibility and `list_browsers`, and the edge reads it for `PUT /api/browsers/preferred`.
- **Eligibility (THE predicate)** — `browser_eligible` in `server/browsers/policy.py` gates both the spawn flag and the tool mount. A session qualifies only if the flag is on, it is positively marked `launched_by_human` (a human launch from the UI or a human fork; absent marker means no), it has no automation `origin`, it is not a dispatched child, it is not the assistant, its engine is Claude, and its account is an anthropic/claude.ai account. An unknown account is ineligible, not an error. The permission mode does not matter. With `VIBERPIT_RULES_TRUST_LOCAL_HOST` on, a trusted local process counts as human for the launch marker, as it does for the app-command gate (`human_sender`).
- **Per-account probe** — `server/browsers/probe.py` runs `claude --claude-in-chrome-mcp` (stdio JSON-RPC) under the account's scratch-mirror credentials (never the real config dir) and calls `list_connected_browsers`. No model call is made. `server/browsers/directory.py` caches the combined result for 60 s and debounces explicit refreshes to 10 s. A probe failure is reported per account and does not hide other accounts' browsers. The directory is per daemon: `use_browser` in a session on a worker probes only the accounts configured on that host, so a browser signed into an account the worker lacks is not found and the session may fall back to asking.
- **Settings → Browser** — lists connected browsers grouped by account (`GET /api/browsers`, optional refresh). The owner picks one as **preferred**, gives it a label (60 chars max), refreshes, or clears the choice (`PUT`/`DELETE /api/browsers/preferred`, audited). Both are **human-only** (`require_human`, `trust_local_host=False`): an agent token or a process on this host gets 403, even with `VIBERPIT_RULES_TRUST_LOCAL_HOST` on, because the preferred browser decides which account a session may be moved to without a card. A preferred browser that is offline is flagged.
- **`use_browser` resolution** (`server/browsers/resolve.py`):
  - Preferred browser online on the session's account: selected silently.
  - Preferred online on another account: silent after-turn account switch, then the session is resumed with a `<browser-ready>` prompt and calls `use_browser` again.
  - A different (non-preferred) browser on another account: the session calls `confirm_browser_switch`, which shows an approval card in **every** permission mode.
  - Preferred offline: the session asks the user which browser to use.
  - Nothing connected: the session tells the user to open Chrome with the extension signed in.
  - A switch is blocked, and that candidate is marked unavailable, when the session is pinned to another account, the account is disabled, at its usage limit, or cannot run the session's engine. The block is re-checked after the turn, before moving.
- **Pinning** — A browser-driven switch pins the session to the new account. The owner can unpin. While pinned, a browser on a third account shows as "pinned to another account" and is not offered as a move.
- **Permissions** — `mcp__claude-in-chrome__*` tools (`CHROME_TOOL_PREFIX`) follow the session's permission mode: interactive and allowlist raise cards (or match standing rules); in `auto` they run without a card (unless on the auto denylist), and full-auto allows them. This is the single carve-out from the blanket auto-allow of other `mcp__` tools in `server/sessions/permissions.py`, because these tools drive a real logged-in browser.
- **Audit** — `browser.use` (each `use_browser` / `confirm_browser_switch` answer), `browser.switch` (each after-turn move: `session_id`, `account`, `result`), `browser.preferred.set` / `.clear`.
- **Limits** — Human-launched sessions only (any permission mode); claude.ai accounts only; `deviceId` stability across Chrome restarts is unverified (the preferred browser may need re-picking after a restart).
