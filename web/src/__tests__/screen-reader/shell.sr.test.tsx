/**
 * J1 — the shell, as a screen reader hears it (#1416).
 *
 * Journey J1 (docs/audits/wcag-2.2-aa-conformance.md §3): "Each page announces
 * its title and one heading. Landmarks are listed and named. The current
 * section is identifiable." This mounts the REAL shell and route table
 * (`renderApp`) and walks it with the virtual reader: landmark navigation,
 * heading navigation, and the reading cursor over the Sections nav.
 */
import { describe, it, expect, vi, afterEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import { renderApp } from '@/test/renderApp'
import { headingsByNavigation, heard, landmarksByNavigation, readThrough, settle, startReader, virtual } from './sr'

vi.mock('@/ws/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/ws/client')>()
  return {
    ...actual,
    useSessionSocket: () => ({
      attach: vi.fn(), detach: vi.fn(), interrupt: vi.fn(), prompt: vi.fn(),
      sendInterrupt: vi.fn(), permissionResponse: vi.fn(), answerQuestion: vi.fn(),
      setPermissionMode: vi.fn(), cancelQueued: vi.fn(), command: vi.fn(),
      activity: vi.fn(), on: vi.fn(), off: vi.fn(),
      connectionState: 'connected' as const, socket: null,
    }),
  }
})

// The api CLIENT is faked (as in AppShell.test.tsx); every hook the shell
// mounts stays real. `[]` is the default answer.
vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  const { appSettings, session } = await import('@/test/factories')
  return {
    ...actual,
    api: {
      get: vi.fn(async (path: string): Promise<unknown> => {
        if (path === '/sessions' || path.startsWith('/sessions?')) return [session({ id: 'a', name: 'First' })]
        if (path === '/fleet/hosts') return { hosts: [] }
        if (path === '/config') return { adoptionEnabled: false }
        if (path === '/settings') return appSettings()
        return []
      }),
      post: vi.fn(async () => ({})),
      put: vi.fn(async () => ({})),
      patch: vi.fn(async () => ({})),
      del: vi.fn(async () => undefined),
    },
  }
})

afterEach(async () => {
  await virtual.stop()
  window.history.replaceState(null, '', '/')
})

/**
 * The sections J1 walks, with the Sections-nav label of each. Sessions and
 * Settings are the two whose real pages mount against this thin fake client;
 * Pipeline, Roadmap and Delivery need an EventSource and their fixture sets
 * (see features/settings/pageContract.test.tsx, which pins their one-h1 /
 * title contract structurally).
 */
const SECTIONS: [string, string][] = [
  ['/sessions', 'Sessions'],
  ['/settings', 'Settings'],
]

async function shellAt(path: string) {
  renderApp({ path, mode: 'desktop' })
  await screen.findByRole('navigation', { name: 'Sections' })
  await screen.findByRole('heading', { level: 1 })
  await settle()
  // Settings redirects to its first section and lazy-loads it, so the first h1
  // can be a transient one; wait for the settled page's heading.
  await screen.findByRole('heading', { level: 1 })
  await settle()
  await startReader()
}

describe('J1 — shell landmarks, the page heading and the current section', () => {
  it('lists the navigation and main landmarks, each named or uniquely typed', async () => {
    await shellAt('/sessions')
    const landmarks = await landmarksByNavigation()
    expect(landmarks).toContain('navigation, Sections')
    expect(landmarks.some((l) => l === 'main' || l.startsWith('main,'))).toBe(true)
    // Every navigation landmark carries a name: two unnamed navs would be
    // indistinguishable in a landmark list.
    for (const l of landmarks.filter((x) => x.startsWith('navigation'))) {
      expect(l).toMatch(/^navigation, \S/)
    }
  })

  it.each(SECTIONS)('at %s: one level-1 heading, reachable by heading navigation, matching the title', async (path) => {
    await shellAt(path)
    const h1s = (await headingsByNavigation()).filter((h) => h.endsWith(', level 1'))
    expect(h1s).toHaveLength(1)
    const name = /^heading, (.+), level 1$/.exec(h1s[0])?.[1]
    expect(name).toBeTruthy()
    // The page title (what the browser tab / AT window title announces) names the same page.
    expect(document.title).toContain(name)
  })

  it.each(SECTIONS)('at %s the %s link is the one spoken as "current page"', async (path, label) => {
    await shellAt(path)
    // Read the Sections nav from its start, as a user arrowing through it.
    await virtual.perform(virtual.commands.moveToNextNavigation)
    await readThrough('end of navigation')
    const current = (await heard()).filter((p) => p.startsWith('link,') && p.includes('current page'))
    expect(current).toEqual([`link, ${label}, current page`])
  })
})

describe('J1 — negative control: the same assertions fail on a seeded shell', () => {
  it('an unnamed nav, no h1 and no aria-current produce none of the phrases above', async () => {
    render(
      <>
        <nav><a href="/sessions">Sessions</a><a href="/settings">Settings</a></nav>
        <nav><a href="/x">X</a></nav>
        <main><h2>Not a page title</h2></main>
      </>,
    )
    await startReader()
    const landmarks = await landmarksByNavigation()
    expect(landmarks).not.toContain('navigation, Sections')
    expect(landmarks.filter((l) => l.startsWith('navigation')).every((l) => /^navigation, \S/.test(l))).toBe(false)
    expect((await headingsByNavigation()).filter((h) => h.endsWith(', level 1'))).toHaveLength(0)
    await virtual.perform(virtual.commands.moveToNextNavigation)
    await readThrough('end of navigation')
    expect((await heard()).some((p) => p.includes('current page'))).toBe(false)
  })
})
