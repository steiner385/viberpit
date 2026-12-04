/**
 * The top-level routes the cross-browser gates cover, and "this page has settled".
 * One list: the viewport matrix (#1412) and the adaptation gate (#1416) must not
 * drift into covering different pages.
 */
import { expect, type Page } from '@playwright/test'
import { installSeededApi } from '../fixtures/seed'
import { replayFrame, wire } from '../fixtures/wsFrames'

export const ROUTES = [
  { path: '/sessions', name: 'Sessions' },
  { path: '/pipeline', name: 'Pipeline' },
  { path: '/roadmap', name: 'Roadmap' },
  { path: '/delivery', name: 'Delivery' },
  { path: '/settings/general', name: 'Settings' },
] as const

export type Route = (typeof ROUTES)[number]

/**
 * Open `route` on the seeded backend and wait until it is settled, not just mounted:
 * the pages are lazy chunks plus queries, and a check run against a skeleton passes
 * for the wrong reason (and fails differently on a slower engine). An error page is
 * not a settled page either — it once stood in for two of these routes unnoticed.
 */
export async function openSeededRoute(page: Page, route: { path: string }): Promise<void> {
  await installSeededApi(page)
  await page.goto(route.path)
  await expectSettled(page, route)
}

async function expectSettled(page: Page, route: { path: string }): Promise<void> {
  await expect(page.locator('main')).toHaveCount(1)
  await expect(page.locator('[aria-busy="true"]')).toHaveCount(0)
  await expect(page.getByText('This page hit a problem')).toHaveCount(0)
  if (route.path === '/sessions') await expect(page.getByText('Refactor the importer')).toBeVisible()
  // The section renders nothing (and nothing busy) until its settings query lands;
  // the chassis and the nav alone passed for the page (#1416).
  if (route.path === '/settings/general') await expect(page.locator('main input').first()).toBeVisible()
}

/** The seeded session the device checks open — idle, so its composer takes a draft. */
export const SEEDED_SESSION = { path: '/sessions/seed-idle', name: 'Open session' } as const

/** The open session's socket, for the connection-loss journey (J8). */
export interface SeededSocket {
  /** Close every open socket and refuse each reconnect until `restore()`. */
  drop(): Promise<void>
  restore(): void
}

/**
 * Open a seeded session and wait for its composer: the J2/J3/J8 starting point.
 * The seed's socket stays silent, which leaves an open session loading forever;
 * here every attach is answered with an empty replay, so the session settles.
 */
export async function openSeededSession(page: Page): Promise<SeededSocket> {
  let down = false
  const open: { close: () => Promise<void> }[] = []
  await installSeededApi(page)
  // Registered after the seed's silent socket, so this one answers.
  await page.routeWebSocket('**/ws', (ws) => {
    if (down) { void ws.close(); return }
    open.push(ws)
    ws.onMessage((msg) => {
      const frame = JSON.parse(msg.toString()) as { type: string; sessionId?: string }
      if (frame.type === 'attach' && frame.sessionId) ws.send(wire(replayFrame(frame.sessionId, [])))
    })
  })
  await page.goto(SEEDED_SESSION.path)
  await expectSettled(page, SEEDED_SESSION)
  await expect(page.getByRole('textbox', { name: 'Message', exact: true })).toBeVisible()
  return {
    async drop() {
      down = true
      for (const ws of open.splice(0)) await ws.close()
    },
    restore() { down = false },
  }
}
