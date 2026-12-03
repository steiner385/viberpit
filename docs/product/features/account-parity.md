---
slug: account-parity
parent: config-library-snapshots
title: Account Parity
state: live
links:
  code: [src/viberpit/configdir.py, server/sessions/scratch_config.py, server/sessions/account_auth.py, server/claudeai/connectors.py, server/claudeai/parity.py, server/claudeai/lifted.py, server/api/library.py, web/src/features/settings/sections/AccountParitySection.tsx, web/src/features/settings/settingsDefs.ts, web/src/api/hooks.ts]
  prs: []
---

# Account Parity

Make every claude.ai account look like one account: the same skills, agents, plugins, MCP servers and claude.ai connectors in every session, wherever ViberPit rotates it.

**Problem** — The operator holds several claude.ai Max accounts only because one account's weekly
token allowance is too small. ViberPit already shared plugins, commands, settings and MCP server
definitions across the per-account config dirs, but not `skills/` or `agents/`, and each claude.ai
account's connectors (Gmail, Drive, Hugging Face, …) are held by Anthropic per account. A session
rotated onto another account silently lost capabilities, and nothing showed which account was
missing what.

**Target users** — The operator running sessions across several claude.ai accounts who wants them
to behave as one.

**Desired outcome** — `skills/` and `agents/` are shared from `~/.claude` into every account dir
like `plugins/` (a private real copy an account already holds is kept, never deleted or merged; the
assistant drawer's isolated config still excludes them). Settings › Account parity shows a matrix of
connectors, skills and agents × accounts with a text-and-icon state per cell (present, missing, not
eligible, needs re-login, unknown, private copy). The connector list is read per account with that
account's own OAuth token (`GET /v1/mcp_servers`, the same call the Claude CLI makes; needs scope
`user:mcp_servers`) and cached for 15 minutes; Refresh re-reads it once.

"Use in all sessions" **lifts** one connector: its URL becomes a shared ViberPit MCP server, signed
in once through the existing MCP auth flow and shared by every account and runner. Lift is per
connector, behind a confirmation, because accounts may be connected to *different* upstream
identities (e.g. work vs personal Google): after a lift every session uses the one sign-in. No
dedupe code exists or is needed: the Claude CLI itself hides a claude.ai connector that duplicates a
signed-in, manually-configured server with the same URL, and keeps the claude.ai copy while the
lifted one still needs sign-in. Missing cells link to claude.ai's connector settings.

**Success metrics** — (unknown — needs owner input). Observable candidates: number of `missing`
connector cells over time; `claudeai_connector_lifted` audit events.

**Non-goals** — Copying connectors or skills onto other claude.ai accounts automatically. The
2026-11-29 spike (`docs/superpowers/specs/spikes/2026-11-29-claudeai-sync-spike.md`) found no
supported write path: `/v1/mcp_servers` allows only `GET`, claude.ai's own web API refuses OAuth
tokens, and claude.ai skills are unreachable with the CLI token. The only remaining route is
driving a logged-in browser session, deliberately not built without the owner's decision.
Conversations, projects and memories are out of scope.

**Notes** — Design: `docs/superpowers/specs/2026-11-29-account-parity-design.md`; plan:
`docs/superpowers/plans/2026-11-29-account-parity.md`. Connector identity across accounts is
`dir:<directory_entry_id>`, else `url:<normalized url>` with userinfo, query and fragment dropped,
so a key never carries a secret into audit details or API responses. workers (rocky, dobby) need no propagation: they
mount the primary's `~/.claude` and `~/.claude-accounts` (`docs/runbooks/rocky-session-host.md`). Lift is
refused on a worker host. Refresh is on demand (the Refresh button) plus a 15-minute in-memory cache;
there is no background refresh. A lifted connector not yet signed in shows as "Lifted — sign in to
finish" with a Finish sign-in action. Lift reuses an existing shared server only when its URL
matches the Claude CLI's dedupe signature (query included), so the CLI suppresses the claude.ai copy.

**Evidence** — `src/viberpit/configdir.py` (`SHARE_ALLOWLIST`, `SHARED_USER_DIRS`,
`private_user_dirs`); `server/claudeai/connectors.py` (inventory, `connector_key`,
`normalize_url`); `server/claudeai/parity.py` (`build_parity`); `server/claudeai/lifted.py`
(lift registry); `server/api/library.py` (`GET /parity`, `POST /parity/connectors/{key}/lift`);
tests `tests/test_configdir_isolation.py`, `server/tests/test_claudeai_*.py`,
`web/src/features/settings/sections/AccountParitySection.test.tsx`.
