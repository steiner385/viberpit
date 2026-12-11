/**
 * J5 — archive a session, then undo, by ear (#1416).
 *
 * "The toast is announced, stays until dismissed, and Undo can be reached."
 * The REAL `useCloseSession` mutation raises the toast into the REAL
 * `AppToaster` (sonner), against a faked api client. Sonner's toaster region is
 * mounted before the toast arrives, which is what makes the toast a live-region
 * addition rather than an unannounced insertion.
 */
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
// eslint-disable-next-line no-restricted-imports -- test teardown clears the live sonner pills the facade raised
import { toast } from 'sonner'
import { notify } from '@/shell/notify'
import { AppToaster } from '@/shell/AppToaster'
import { QK, useCloseSession } from '@/api/hooks'
import { session } from '@/test/factories'
import { stubMatchMedia } from '@/test/matchMedia'
import { announcements, resetLog, settle, startReader, virtual } from './sr'

vi.mock('@/ws/client', () => ({ useSessionSocket: () => ({ on: vi.fn(), off: vi.fn() }) }))
vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return {
    ...actual,
    api: {
      get: vi.fn(async () => []),
      post: vi.fn(async () => ({})),
      put: vi.fn(async () => ({})),
      patch: vi.fn(async () => ({})),
      del: vi.fn(async () => undefined),
    },
  }
})

// Sonner reads `prefers-color-scheme` (theme="system"); jsdom has no matchMedia.
beforeEach(() => { stubMatchMedia([]) })

afterEach(async () => {
  await virtual.stop()
  act(() => { toast.dismiss() })
  vi.useRealTimers()
})

function ArchiveButton() {
  const archive = useCloseSession()
  return <button type="button" onClick={() => archive.mutate('s1')}>Archive</button>
}

/** From the top of the document, Tab until the reader speaks `phrase` (or give up). */
async function tabUntil(phrase: string): Promise<string> {
  await resetLog()
  ;(document.activeElement as HTMLElement | null)?.blur()
  for (let i = 0; i < 10; i++) {
    await virtual.press('Tab')
    if ((await virtual.lastSpokenPhrase()) === phrase) break
  }
  return virtual.lastSpokenPhrase()
}

async function mountAndArchive() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  qc.setQueryData(QK.sessions, [session({ id: 's1', name: 'Fix the login flow' })])
  render(
    <QueryClientProvider client={qc}>
      <AppToaster />
      <ArchiveButton />
    </QueryClientProvider>,
  )
  await settle()
  await startReader()
  fireEvent.click(screen.getByRole('button', { name: 'Archive' }))
  await screen.findByText('Archived Fix the login flow')
  await settle()
}

describe('J5 — the archive toast', () => {
  it('is announced politely when it appears, with its Undo action', async () => {
    await mountAndArchive()
    const said = (await announcements()).filter((a) => a.includes('Archived Fix the login flow'))
    expect(said).toHaveLength(1)
    expect(said[0]).toMatch(/^polite: /)
    expect(said[0]).toContain('Undo')
  })

  it('Undo is reachable by Tab and spoken as a named button', async () => {
    await mountAndArchive()
    expect(await tabUntil('button, Undo')).toBe('button, Undo')
    expect(document.activeElement).toHaveTextContent('Undo')
  })

  // The pill now leaves after PILL_DURATION_MS (8 s); WCAG SC 2.2.1 is met by the
  // notification history, where the Undo entry persists. Within the pill window it
  // must outlast sonner's default 4 s timeout, with Undo still named and reachable.
  it('outlasts the default sonner timeout — still there, Undo still named', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    await mountAndArchive()
    await act(async () => { vi.advanceTimersByTime(6_000) })
    await settle()
    expect(screen.getByText('Archived Fix the login flow')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Undo' })).toBeInTheDocument()
    // …and the reader can still get to it.
    expect(await tabUntil('button, Undo')).toBe('button, Undo')
  })
})

describe('J5 — negative controls', () => {
  it('a pill left to its timeout is gone a minute later', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    render(<AppToaster />)
    await settle()
    act(() => { notify.success('Archived Fix the login flow', { action: { label: 'Undo', onClick: () => {} } }) })
    await screen.findByText('Archived Fix the login flow')
    await act(async () => { vi.advanceTimersByTime(60_000) })
    await settle()
    expect(screen.queryByText('Archived Fix the login flow')).toBeNull()
  })

  it('a "toast" inserted outside any live region is never announced', async () => {
    const { rerender } = render(<div />)
    await startReader()
    rerender(<div><p>Archived Fix the login flow</p><button type="button">Undo</button></div>)
    await settle()
    expect(await announcements()).toEqual([])
  })
})
