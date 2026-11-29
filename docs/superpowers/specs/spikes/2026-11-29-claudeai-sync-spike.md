# Spike: claude.ai sync write surface (2026-11-29)

Plan: `docs/superpowers/plans/2026-11-29-account-parity.md` Task 2. Probed with the CLI OAuth
token of one account; tokens and account identities redacted. CLI binary: 2.1.332.

## 1. How the CLI names and dedupes claude.ai connectors

- Name: `` `claude.ai ${display_name}` ``, with ` (2)`, ` (3)` … appended on display-name
  collision. This is the string `disabledMcpServers` / `deniedMcpServers` match.
- **The CLI already dedupes.** `EAt(claudeAiServers, manualServers)` builds a signature for every
  manually-configured server (`bI`: `url:<normalized url>` for http/sse, `stdio:<cmd>[:env]` for
  stdio) and drops any claude.ai connector with the same signature
  (`Suppressing claude.ai connector "<k>": duplicates manually-configured "<name>"`).
  A manual server is NOT used for suppression when it is disabled (`vi(k)`), when its http/sse
  OAuth state needs auth (`_9t`), or when it holds an expired access token with no refresh token
  (`sWo`). So a lifted server suppresses the claude.ai copy only once it is signed in, which is the
  spec's "dedupe waits for lift login" behaviour, natively.
- Consequence: ViberPit needs **no** dedupe code. Lifting `{type: "http", url}` with the same URL
  is sufficient.

## 2. Connector create with the CLI OAuth token: UNSUPPORTED

- `OPTIONS /v1/mcp_servers` → 405, `Allow: GET`. `POST /v1/mcp_servers` (empty body) → 405,
  `Allow: GET`. `GET /v1/mcp_servers/{id}` → 404 (no item resource).
- `https://claude.ai/api/organizations` → 403 `oauth_token_not_accepted` ("This endpoint does not
  accept OAuth access tokens"). The web app's own API needs a browser session.
- The CLI binary contains no write call to `mcp_servers`.
- Nothing was created; no cleanup needed.

## 3. claude.ai skills with the CLI OAuth token: UNSUPPORTED

- `GET /v1/skills?beta=true` → 403: scope must be any of `org:skills, user:developer,
  user:managed_agents, user:skills, workspace:developer, workspace:skills` (the CLI token has none).
- `GET /api/claude_code/skills?organization_uuid=…` → 403 `oauth_token_not_accepted` (and in the
  CLI it is a skill-health dashboard behind `tengu_skills_dashboard_enabled`, not a skills list).

## 4. Connected / needs-auth state in the list: ABSENT

Entry keys: `additional_install, cached_discover_response, cached_init_response, created_at,
default_max_permission, directory_entry_id, discover_support, display_name, eligibility_reason,
eligible, enterprise_managed, icon_url, id, label, stateless, tools, type, url, url_reportable`.
No auth/connected field, so `needs_connect` is always None. List envelope: `{data, next_page}`.

## Gate outcome

- Auto-copy (plan Task 6): no supported write path. The only remaining route is driving a
  claude.ai browser session, which the design forbids without the owner's go-ahead. Task 6 is
  dropped (a dormant switch over an always-409 route would be dead code); the parity view's
  "Open on claude.ai" checklist is the v1 answer.
- claude.ai skills rows: omitted.
