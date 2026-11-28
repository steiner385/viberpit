/**
 * Dev servers in the Browser tab (D-18). The session's detected dev servers are
 * listed with an Open that goes to the VIEWER's browser: a link opens exactly the
 * server's URL in a new tab. A native session also offers "Open a browser" for the
 * desktop its windows open on. The tab is listed for a session with a dev server.
 * Neither width scrolls sideways. The API is mocked with `page.route`, like the other
 * session specs.
 */
import { test, expect, type Page } from '@playwright/test'
import { replayFrame, wire } from './fixtures/wsFrames'

const sid = 'dev-servers'

const SERVERS = [
  {
    port: 5173, address: '127.0.0.1', bind: 'loopback', pid: 4242,
    label: 'npm run dev -- --config vite.config.with.a.rather.long.name.ts --strictPort',
    title: '<img src=x onerror="window.__pwned=1"> Vite App — a page title long enough to need truncating on a phone',
    open: { kind: 'local-link', url: 'http://127.0.0.1:5173/' },
  },
  {
    port: 8080, address: '0.0.0.0', bind: 'all', pid: 4300, label: 'node vite --host',
    open: { kind: 'tailnet-link', url: 'http://100.64.0.2:8080/' },
  },
]

interface Opts {
  servers?: unknown[]
  /** The reply to "Open a browser" (`POST /api/sessions/{id}/browser/open`). */
  browserOpenReply?: { status: number; json: unknown }
}

async function openSession(page: Page, width: number, { servers = SERVERS, browserOpenReply }: Opts) {
  await page.setViewportSize({ width, height: 900 })
  // `window.open` is recorded, never followed.
  await page.addInitScript(() => {
    const w = window as unknown as { __opened: unknown[][] }
    w.__opened = []
    window.open = (...args: unknown[]) => { w.__opened.push(args); return null }
  })
  await page.route('**/api/**', (route) => route.fulfill({ json: [] }))
  await page.route('**/api/sessions', (route) => route.fulfill({ json: [{
    id: sid, name: 'Dev servers', accountName: 'alice', engine: 'claude_code', status: 'idle',
    displayMode: 'native', host: 'dobby',
    createdAt: '2026-11-05T10:00:00Z', updatedAt: '2026-11-05T10:00:00Z',
  }] }))
  await page.route('**/api/config', (route) => route.fulfill({ json: { repoRoot: '', adoptionEnabled: false } }))
  await page.route('**/api/daemon/health', (route) => route.fulfill({ json: { status: 'ok' } }))
  await page.route(`**/api/sessions/${sid}/diff**`, (route) => route.fulfill({ status: 404, json: { detail: 'no worktree' } }))
  await page.route(`**/api/sessions/${sid}/dev-servers**`, (route) => route.fulfill({ json: { host: 'dobby', servers } }))
  const browserOpens: string[] = []
  await page.route(`**/api/sessions/${sid}/browser/open`, (route) => {
    browserOpens.push(new URL(route.request().url()).pathname)
    return route.fulfill(browserOpenReply ?? { json: { ok: true } })
  })
  await page.routeWebSocket('**/ws', (ws) => ws.onMessage((msg) => {
    const frame = JSON.parse(msg.toString()) as { type: string }
    if (frame.type === 'attach') ws.send(wire(replayFrame(sid, [], { totalTurns: 0 })))
  }))
  await page.goto('/')
  await page.getByRole('button', { name: /open session dev servers/i }).click()
  return browserOpens
}

async function noOverflow(page: Page) {
  const panel = page.locator('#tab-panel-browser')
  const p = await panel.evaluate((el) => ({ scrollWidth: el.scrollWidth, clientWidth: el.clientWidth }))
  expect(p.scrollWidth).toBeLessThanOrEqual(p.clientWidth)
  const doc = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth, clientWidth: document.documentElement.clientWidth,
  }))
  expect(doc.scrollWidth).toBeLessThanOrEqual(doc.clientWidth)
}

const section = (page: Page) => page.getByRole('region', { name: 'Dev servers' })

for (const width of [1440, 390]) {
  test(`the tab lists the dev servers and their links open as given at ${width}px`, async ({ page }) => {
    const browserOpens = await openSession(page, width, {})
    await page.getByRole('tab', { name: 'Browser' }).click()
    await expect(page).toHaveURL(/view=browser/)

    const list = section(page)
    await expect(list.getByText(':5173')).toBeVisible()
    await expect(list.getByText(':8080')).toBeVisible()
    await expect(list.getByText('Also reachable from your network')).toHaveCount(1)
    // The untrusted title is text: the markup shows, nothing runs.
    await expect(list.getByText(/<img src=x/)).toBeVisible()
    expect(await page.evaluate(() => (window as unknown as { __pwned?: number }).__pwned)).toBeUndefined()
    await noOverflow(page)
    await page.screenshot({ path: `/tmp/d18-${width}.png` })

    await list.getByRole('button', { name: 'Open :5173 in a new tab' }).click()
    await list.getByRole('button', { name: 'Open :8080 in a new tab' }).click()
    const opened = await page.evaluate(() => (window as unknown as { __opened: unknown[][] }).__opened)
    expect(opened).toEqual([
      ['http://127.0.0.1:5173/', '_blank', 'noopener,noreferrer'],
      ['http://100.64.0.2:8080/', '_blank', 'noopener,noreferrer'],
    ])
    expect(browserOpens).toEqual([])
    await noOverflow(page)
  })
}

test('nothing detected: the empty state sits above the native notice', async ({ page }) => {
  await openSession(page, 1440, { servers: [] })
  await page.getByRole('tab', { name: 'Browser' }).click()
  await expect(section(page).getByText(
    'No dev servers detected — when the session starts one (e.g. npm run dev), it shows up here.')).toBeVisible()
  await expect(page.getByText(/opens windows on dobby's desktop/i)).toBeVisible()
})

test('Open a browser posts to the session and shows no error on success', async ({ page }) => {
  const browserOpens = await openSession(page, 1440, {})
  await page.getByRole('tab', { name: 'Browser' }).click()
  await page.getByRole('button', { name: 'Open a browser' }).click()
  await expect.poll(() => browserOpens.length).toBe(1)
  expect(browserOpens).toEqual([`/api/sessions/${sid}/browser/open`])
  await expect(page.getByRole('alert')).toHaveCount(0)
})

test('a refused Open a browser says why in plain words', async ({ page }) => {
  await openSession(page, 390, {
    browserOpenReply: { status: 409, json: { detail: 'native display unavailable' } },
  })
  await page.getByRole('tab', { name: 'Browser' }).click()
  await page.getByRole('button', { name: 'Open a browser' }).click()
  await expect(page.getByRole('alert')).toHaveText(/^The host desktop is not available/)
})
