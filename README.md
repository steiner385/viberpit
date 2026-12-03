<p align="center">
  <img src="web/public/brand/viberpit-logo-horizontal.png" alt="ViberPit" width="520">
</p>
<p align="center"><em>Code it. Vibe it. Ship it.</em></p>

# ViberPit

*Formerly ccswitch / cc-account-switcher.*

The cockpit for builders who'd rather create than click around: run and switch
between live AI coding-agent sessions across several accounts, with automatic usage-aware
account rotation. The CLI is installed as `viberpit`; `ccswitch` remains an alias for one release.
See `docs/` for the design spec and `docs/product/guides/viberpit-rebrand.md` for the brand.

Source-available for reference. No license is granted; all rights reserved.

## Usage

```bash
viberpit add <name> --email you@gmail.com   # capture an account (browser login)
viberpit list                               # live usage + reset times (America/New_York)
ccrun -- -p "prompt"                         # headless: best account, auto-retry on limit
ccmax                                        # interactive: best account, auto switch + --resume on limit
viberpit use [name]                          # print `export CLAUDE_CONFIG_DIR=…` for a chosen/best account
```

### Using with `claude agents` (and multiple concurrent sessions)

An account is a `CLAUDE_CONFIG_DIR`. An **agent view** (`claude agents`), every session it
dispatches, those sessions' sub-agents, and the supervising daemon all share the one
`CLAUDE_CONFIG_DIR` they were launched under — i.e. **one agent view = one account** (one set
of 5h/weekly limits). Views under different config dirs are fully isolated (separate daemons,
separate token lineages) and run concurrently without interference.

Pin a shell (and anything you launch from it) to a chosen account with `viberpit use`:

```bash
# Most-headroom account:
eval "$(viberpit use)"        # sets CLAUDE_CONFIG_DIR in this shell
claude agents                 # agent view + all dispatched sessions run on that account
# or: claude          (interactive)   /   claude -p "…"   (headless)

# A specific account:
eval "$(viberpit use secondary)"
claude agents
```

**Parallel throughput across all three accounts** — run one agent view per account, each in
its own terminal/shell:

```bash
# terminal 1
eval "$(viberpit use primary)";   claude agents
# terminal 2
eval "$(viberpit use secondary)"; claude agents
# terminal 3
eval "$(viberpit use kindash)";   claude agents
```

Notes:
- You cannot split one view's sub-agents across accounts — they inherit the view's account by
  design (usage is billed per account). Spread *views*, not sub-agents.
- `viberpit use` (no name) picks the most-headroom account and places a short soft reservation,
  so running it back-to-back for several terminals spreads them across different accounts.
- `ccmax`/`ccrun` are for a *single* session that should auto-rotate on a limit; the agent view
  is long-lived and manages many sessions, so pin it with `viberpit use` and re-pin a new view
  to a fresher account when `viberpit list` shows the current one running low.

## ViberPit web

A browser-based multi-account Claude session manager. It pairs the CLI core above with a FastAPI
backend and a React/TypeScript web UI so you can launch and monitor Claude sessions from any device
on your Tailscale network — including a phone or tablet.

**What it is:**
- **Backend** — FastAPI server that spawns PTY-backed Claude sessions, multiplexes terminal I/O
  over WebSockets, tracks per-account usage, and auto-rotates accounts on a usage limit (waiting
  for the current turn to finish before switching).
- **Web UI** — React 19 + Tailwind dashboard: live account usage, session list with status
  (working/idle/limited/ended), inline xterm.js terminal, and a helper-key bar for touch screens.

### Run (local + Tailscale)

#### 1. Environment setup

```bash
# Required in production; optional in local dev (credentials will be stored unencrypted if unset)
export VIBERPIT_MASTER_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"

# Recommended — signs the HTTP session cookie
export VIBERPIT_SESSION_SECRET="$(python -c 'import secrets; print(secrets.token_hex(32))')"

# Restrict access to your own tailnet identity (comma-separated node names or email addresses)
export VIBERPIT_TAILNET_ALLOWLIST="you@example.com"

# Optional overrides (defaults shown)
# VIBERPIT_HOST=127.0.0.1
# VIBERPIT_PORT=8787
# VIBERPIT_DB_URL=sqlite+aiosqlite:///~/.claude-accounts/ccswitch.db
```

Or copy `.env.example` → `.env` and fill in values; the server loads it automatically when run
from a shell. A systemd-managed edge or daemon ignores `.env` and reads its service environment only.

#### 2. Install and build

```bash
# Backend deps
pip install -e ".[server]"

# Build the web UI (output goes to web/dist/, served by FastAPI)
cd web && npm install && npm run build && cd ..
```

#### 3. Start the server

```bash
uvicorn server.app:app --host 127.0.0.1 --port 8787
```

The server serves both the API and the compiled web assets.

#### 4. Expose to your phone via Tailscale (nginx + tailscale cert)

The server binds to `127.0.0.1:8787`. Expose it over HTTPS on the tailnet via nginx:

```bash
# One-time setup on the host (requires root)
sudo tailscale cert \
    --cert-file /etc/viberpit/dobby.tail0dd570.ts.net.crt \
    --key-file  /etc/viberpit/dobby.tail0dd570.ts.net.key \
    dobby.tail0dd570.ts.net
sudo cp deploy/viberpit-tailnet.nginx /etc/nginx/sites-available/viberpit-tailnet
sudo ln -sf /etc/nginx/sites-available/viberpit-tailnet /etc/nginx/sites-enabled/
sudo nginx -t && sudo nginx -s reload
sudo cp deploy/viberpit-cert-renew.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now viberpit-cert-renew.timer
```

Open `https://dobby.tail0dd570.ts.net/` on your phone (substitute your host's tailnet name). The server
never binds to a public interface. The live deployment instead serves the host-independent
`https://viberpit.tail0dd570.ts.net` (Tailscale Service `svc:viberpit`) from the primary; see
`deploy/README.md` § "HTTPS on the tailnet".

#### Development (hot reload)

```bash
# Backend with auto-reload
uvicorn server.app:app --reload --host 127.0.0.1 --port 8787

# Frontend dev server (proxies /api → :8787)
cd web && npm run dev      # → http://localhost:5173
```

### SECURITY — trust model

> **Read this before exposing the server to any network.**

The server identifies callers via two mechanisms, in order:

1. **`Tailscale-User-Login` header** — set by a trusted reverse proxy (e.g. nginx with
   `proxy_set_header Tailscale-User-Login ""` stripping client-supplied values). The
   header is only believed when the direct TCP peer is itself trusted; asserted by
   anyone else it is discarded (with a warning) and the request falls through to (2).
2. **`tailscale whois <X-Real-IP>`** — when the header is absent or was discarded, the
   server calls `tailscale whois`, which verifies the peer against the local tailscaled
   rather than believing what the caller wrote. `X-Real-IP` substitutes for the direct
   peer only when that peer is trusted; otherwise the direct peer is used, so a client
   reaching uvicorn directly cannot spoof it. The value is validated as a real IP
   address before use.

A peer is **trusted** when it is loopback (the whole `127.0.0.0/8` block plus `::1`,
including the IPv4-mapped `::ffff:127.0.0.1` form a dual-stack listener reports), or
when it falls inside `VIBERPIT_TRUSTED_PROXY_IPS` — a comma-separated list of addresses
or CIDR ranges for the case where the proxy is not on the same host. Both header classes
share this one boundary: a proxy is trusted for both or for neither.

This is **only safe when uvicorn is bound to `127.0.0.1`** (the default) and fronted by a
reverse proxy (nginx, as configured in `deploy/viberpit-tailnet.nginx`). Binding to
`0.0.0.0` without a proxy bypasses both guards.

- **Set `VIBERPIT_TAILNET_ALLOWLIST`** to your own tailnet identity (e.g. `you@gmail.com`). An
  empty allowlist permits all authenticated tailnet nodes — only safe on a single-person tailnet.
- **Refresh tokens are encrypted at rest** using AES-256-GCM with a key derived from
  `VIBERPIT_MASTER_KEY` (via keyring or env). Without `VIBERPIT_MASTER_KEY` in production,
  credentials are stored in plaintext at `~/.claude-accounts/store/` (mode 0600).
- **Composed config-dir credentials** (the per-account `CLAUDE_CONFIG_DIR` assembled by
  `compose()`) are plaintext on disk at mode 0600. They are the only unencrypted secret at rest
  and are re-composed from the encrypted source on each session launch.
- **App-level passkey/WebAuthn auth** is implemented, off by default, and required for the `lan` and `public` exposure tiers (`VIBERPIT_WEBAUTHN_ENABLED`, `VIBERPIT_EXPOSURE`; see `docs/product/features/tailnet-identity-auth.md`).
  It is the required gate before exposing the server to any network that is not your personal
  tailnet. This path is deferred to a future release (P4).

### Deploy

The supported deploy path is systemd units on a Tailscale-only host — see `deploy/README.md`
for the runbook. There is no container image; a prior Railway-portable Dockerfile was removed
as unreferenced scaffolding that had drifted from the installed extras and the loopback-bind
auth model (see `server/deploy/`).

---

## Running the web backend (dev)

Install server dependencies:
```bash
pip install -e ".[server]"
```

Set required env vars (see `.env.example`), then start the dev server:
```bash
uvicorn server.app:app --reload --host 127.0.0.1 --port 8787
```

Or copy and fill in `.env.example`:
```bash
cp .env.example .env
# edit .env
uvicorn server.app:app --reload
```
