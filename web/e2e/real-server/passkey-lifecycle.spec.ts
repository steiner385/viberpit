/**
 * Passkeys end to end against the REAL edge (#1410): a real Chromium with a CDP
 * virtual authenticator runs `navigator.credentials.create/get` through the app's
 * own UI, and the FastAPI server verifies them with py_webauthn. Nothing is stubbed.
 *
 * Covered: registration (Settings › Security), usernameless sign-in from a device
 * with no tailnet identity, revocation (its session dies, the passkey is refused),
 * recovery over the tailnet (revoke + enrol a replacement, sign in with it), and the
 * negatives a browser can produce: another user's named login, a replayed assertion
 * (same ceremony and a fresh one), and an unidentified caller trying to enrol.
 *
 * Run: npm run build && npx playwright test -c playwright.real-server.config.ts
 */
import { test, expect, type BrowserContext, type Page, type CDPSession } from '@playwright/test'
import { EDGES } from './servers'

const ALICE = 'alice@example.test'
const BOB = 'bob@example.test'

interface Authenticator { cdp: CDPSession; id: string }
interface StoredCredential {
  credentialId: string; isResidentCredential: boolean; rpId?: string
  privateKey: string; userHandle?: string; signCount: number
}

async function addAuthenticator(page: Page): Promise<Authenticator> {
  const cdp = await page.context().newCDPSession(page)
  await cdp.send('WebAuthn.enable')
  const { authenticatorId } = await cdp.send('WebAuthn.addVirtualAuthenticator', {
    options: {
      protocol: 'ctap2', transport: 'internal', hasResidentKey: true,
      hasUserVerification: true, isUserVerified: true, automaticPresenceSimulation: true,
    },
  })
  return { cdp, id: authenticatorId }
}

async function credentials(a: Authenticator): Promise<StoredCredential[]> {
  const { credentials: list } = await a.cdp.send('WebAuthn.getCredentials', { authenticatorId: a.id })
  return list as StoredCredential[]
}

/** Carry a passkey to another device (what a synced passkey or a security key does). */
async function copyCredential(cred: StoredCredential, to: Authenticator) {
  await to.cdp.send('WebAuthn.addCredential', { authenticatorId: to.id, credential: cred })
}

async function clearCredentials(a: Authenticator) {
  await a.cdp.send('WebAuthn.clearCredentials', { authenticatorId: a.id })
}

/** A browser signed in over the tailnet: `tailscale serve` stamps the identity header. */
async function tailnetDevice(context: BrowserContext, identity: string) {
  await context.setExtraHTTPHeaders({ 'Tailscale-User-Login': identity })
  const page = await context.newPage()
  return { page, auth: await addAuthenticator(page) }
}

/** A browser with no tailnet identity (a LAN phone): it has only its passkey. */
async function bareDevice(context: BrowserContext) {
  const page = await context.newPage()
  return { page, auth: await addAuthenticator(page) }
}

async function enrol(page: Page, label: string) {
  await page.goto('/settings/security')
  await page.getByLabel('Name').fill(label)
  await page.getByRole('button', { name: 'Add a passkey' }).click()
  await expect(page.getByRole('cell', { name: label, exact: true })).toBeVisible()
}

async function revoke(page: Page, label: string) {
  await page.goto('/settings/security')
  await page.getByRole('button', { name: `Revoke ${label}` }).click()
  await page.getByRole('button', { name: 'Revoke passkey' }).click()
  await expect(page.getByRole('cell', { name: label, exact: true })).toHaveCount(0)
}

/**
 * Open /login. A page whose session just died races us there: the app's first
 * 401 runs `location.replace('/login?next=…')` (api/client.ts), and that
 * navigation aborts ours with net::ERR_ABORTED. Either way the browser ends up
 * on the login page, so an aborted goto is retried rather than failed.
 */
async function openLogin(page: Page) {
  for (let attempt = 0; ; attempt++) {
    try {
      await page.goto('/login')
      return
    } catch (err) {
      if (attempt >= 2 || !String(err).includes('net::ERR_ABORTED')) throw err
      await page.waitForLoadState()
    }
  }
}

async function signIn(page: Page, identity = '') {
  await openLogin(page)
  if (identity) await page.getByLabel(/Email or username/).fill(identity)
  await page.getByRole('button', { name: 'Sign in with a passkey' }).click()
}

async function me(page: Page) {
  const r = await page.request.get('/api/auth/me')
  return { status: r.status(), body: r.ok() ? await r.json() : null }
}

test.describe('lifecycle', () => {
  test.use({ baseURL: EDGES.lifecycle })

test('register, sign in, revoke, recover — and the revoked passkey stays dead', async ({ browser }, testInfo) => {
  // The edge outlives a failed attempt, so its passkeys do too: a retry that
  // reused a label would find the old row and pass `enrol` before its own
  // ceremony finished. Labels are unique per attempt.
  const sfx = testInfo.retry ? ` (retry ${testInfo.retry})` : ''
  const LAPTOP = `Laptop${sfx}`
  const REPLACEMENT = `Replacement${sfx}`
  const tailnetCtx = await browser.newContext()
  const phoneCtx = await browser.newContext()
  const laptop = await tailnetDevice(tailnetCtx, ALICE)
  const phone = await bareDevice(phoneCtx)

  // Registration over the tailnet: the browser's create() ceremony, verified by the server.
  await enrol(laptop.page, LAPTOP)
  const [first] = await credentials(laptop.auth)
  expect(first.isResidentCredential).toBe(true)
  expect(first.rpId).toBe('localhost')

  // No tailnet identity: unauthenticated, bounced to /login, then the passkey signs in.
  await copyCredential(first, phone.auth)
  expect((await me(phone.page)).status).toBe(401)
  await phone.page.goto('/pipeline')
  await expect(phone.page).toHaveURL(/\/login\?next=%2Fpipeline$/)
  await phone.page.getByRole('button', { name: 'Sign in with a passkey' }).click()
  await expect(phone.page).toHaveURL(/\/pipeline$/)
  expect(await me(phone.page)).toEqual({
    status: 200, body: { identity: ALICE, scope: 'full', authMode: 'passkey' },
  })

  // Revocation from the tailnet device: the phone's session dies at once...
  await revoke(laptop.page, LAPTOP)
  expect((await me(phone.page)).status).toBe(401)
  // ...and the passkey itself is refused from now on.
  await signIn(phone.page)
  await expect(phone.page.getByRole('alert')).toHaveText('That passkey was not accepted.')
  expect((await me(phone.page)).status).toBe(401)

  // Recovery (FR-G12.11): over the tailnet, enrol a replacement and sign in with it.
  await clearCredentials(laptop.auth)
  await enrol(laptop.page, REPLACEMENT)
  const [replacement] = await credentials(laptop.auth)
  expect(replacement.credentialId).not.toBe(first.credentialId)
  await clearCredentials(phone.auth)
  await copyCredential(replacement, phone.auth)
  await signIn(phone.page)
  await expect(phone.page).not.toHaveURL(/\/login/)
  expect((await me(phone.page)).body).toMatchObject({ identity: ALICE, authMode: 'passkey' })

  // The old passkey, presented again, is still refused.
  await phone.page.context().clearCookies()
  await clearCredentials(phone.auth)
  await copyCredential(first, phone.auth)
  await signIn(phone.page)
  await expect(phone.page.getByRole('alert')).toHaveText('That passkey was not accepted.')

  await tailnetCtx.close()
  await phoneCtx.close()
})

})

test.describe('negatives', () => {
  test.use({ baseURL: EDGES.negatives })

test('negatives: another user, a replayed assertion, an unidentified enrolment', async ({ browser }) => {
  const tailnetCtx = await browser.newContext()
  const phoneCtx = await browser.newContext()
  const laptop = await tailnetDevice(tailnetCtx, ALICE)
  const phone = await bareDevice(phoneCtx)
  await enrol(laptop.page, 'Alice key')
  await copyCredential((await credentials(laptop.auth))[0], phone.auth)

  // Wrong user: a sign-in begun for bob, answered with alice's (discoverable) passkey.
  await signIn(phone.page, BOB)
  await expect(phone.page.getByRole('alert')).toHaveText('That passkey was not accepted.')
  expect((await me(phone.page)).status).toBe(401)

  // Capture a genuine assertion off the wire, then replay it.
  let captured: { ceremonyId: string; credential: unknown } | undefined
  await phone.page.route('**/api/auth/webauthn/login/complete', async (route) => {
    captured = route.request().postDataJSON()
    await route.continue()           // the real server still answers
  })
  await signIn(phone.page)
  await expect(phone.page).not.toHaveURL(/\/login/)
  expect(captured).toBeDefined()
  if (!captured) return
  await phoneCtx.clearCookies()

  // Same ceremony again: single-use challenge.
  const again = await phone.page.request.post('/api/auth/webauthn/login/complete', { data: captured })
  expect(again.status()).toBe(400)
  // Under a fresh ceremony: the signature is bound to the old challenge.
  const fresh = await (await phone.page.request.post('/api/auth/webauthn/login/begin', { data: {} })).json()
  const replay = await phone.page.request.post('/api/auth/webauthn/login/complete', {
    data: { ceremonyId: fresh.ceremonyId, credential: captured.credential },
  })
  expect(replay.status()).toBe(401)
  expect(replay.headers()['set-cookie'] ?? '').not.toContain('viberpit_session')
  expect((await me(phone.page)).status).toBe(401)

  // A device with no identity cannot bootstrap a passkey.
  const begin = await phone.page.request.post('/api/auth/webauthn/register/begin', { data: {} })
  expect(begin.status()).toBe(401)

  await tailnetCtx.close()
  await phoneCtx.close()
})
})
