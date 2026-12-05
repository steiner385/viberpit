import { mkdtempSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { defineConfig, devices } from '@playwright/test'
import { EDGES } from './e2e/real-server/servers'

// Passkeys against the REAL edge (#1410). Every spec under `e2e/` stubs the API;
// these run the FastAPI server itself (fresh SQLite file, passkeys on, serving the
// built `web/dist`) so the browser's own WebAuthn ceremonies meet the server's real
// py_webauthn verification. Needs `npm run build` first and a Python env with
// `.[server]` installed (`VIBERPIT_E2E_PYTHON`, default `python`).
//
// The browser reaches the edge from loopback — the same peer `tailscale serve` is in
// production — so a `Tailscale-User-Login` header stands in for a tailnet sign-in and
// its absence for a device with no tailnet identity.
const PYTHON = process.env.VIBERPIT_E2E_PYTHON ?? 'python'

function edge(origin: string) {
  const port = new URL(origin).port
  const scratch = mkdtempSync(join(tmpdir(), 'viberpit-passkey-e2e-'))
  const db = join(scratch, 'edge.db')
  return {
    command: `${PYTHON} -m uvicorn server.app:app --host 127.0.0.1 --port ${port} --no-proxy-headers`,
    cwd: '..',
    url: `${origin}/login`,
    reuseExistingServer: false,
    timeout: 120_000,
    env: {
      VIBERPIT_DB_URL: `sqlite+aiosqlite:///${db}`,
      // The edge's worktree janitor sweeps `<repo root>/viberpit-sessions/worktrees`,
      // and the default root is ~/GitHub: a local run would reclaim the host's real
      // session worktrees. Point it at this edge's own empty scratch dir.
      VIBERPIT_REPO_ROOT: scratch,
      VIBERPIT_DEV: '1',
      VIBERPIT_EXPOSURE: 'tailnet',
      VIBERPIT_WEBAUTHN_ENABLED: 'true',
      // VIBERPIT_PUBLIC_ORIGIN must be https; a plain-http localhost origin goes here.
      VIBERPIT_ALLOWED_ORIGINS: origin,
      VIBERPIT_SESSION_SECRET: 'e2e-only-session-secret-not-a-real-one',
      VIBERPIT_TAILNET_ALLOWLIST: 'alice@example.test,bob@example.test',
      // In production the browser reaches the edge through root-owned `tailscale serve`,
      // which `identity.attested_front_end_hop` accepts as a person. Here the browser is
      // a same-host user process, which the #2980 gate rightly calls an agent; the
      // operator's documented opt-in stands in for the front-end. (The attestation
      // itself is covered server-side: test_auth*/test_webauthn.)
      VIBERPIT_RULES_TRUST_LOCAL_HOST: 'true',
      VIBERPIT_REMOTE_SESSIONS_ENABLED: 'false',
      VIBERPIT_ASSISTANT_ENABLED: 'false',
    },
  }
}

export default defineConfig({
  testDir: './e2e/real-server',
  fullyParallel: false,
  workers: 1,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI
    ? [['list'], ['junit', { outputFile: 'test-results/e2e-real-server.xml' }]]
    : 'list',
  use: {
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }],
  webServer: Object.values(EDGES).map(edge),
})
