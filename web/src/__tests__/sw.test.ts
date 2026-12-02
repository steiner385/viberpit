import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { beforeEach, describe, expect, it, vi } from 'vitest'

type Handler = (event: unknown) => void
type Note = { tag: string; close: ReturnType<typeof vi.fn>; data?: Record<string, unknown> }

const SRC = readFileSync(resolve(__dirname, '../../public/sw.js'), 'utf8')

function load() {
  const handlers: Record<string, Handler> = {}
  const notes: Note[] = []
  const showNotification = vi.fn(async () => undefined)
  const getNotifications = vi.fn(async (f?: { tag?: string }) =>
    notes.filter((n) => !f?.tag || n.tag === f.tag),
  )
  const fetchMock = vi.fn(async () => ({ ok: true, status: 200 }))
  const win = {
    navigate: vi.fn(async () => win),
    focus: vi.fn(async () => win),
  }
  const clientsStub = {
    matchAll: vi.fn(async () => [win]),
    openWindow: vi.fn(async () => undefined),
  }
  const self = {
    addEventListener: (t: string, h: Handler) => { handlers[t] = h },
    registration: { showNotification, getNotifications },
  }
  new Function('self', 'clients', 'fetch', SRC)(self, clientsStub, fetchMock)
  const waits: Promise<unknown>[] = []
  const event = (extra: object) => ({ waitUntil: (p: Promise<unknown>) => waits.push(p), ...extra })
  return {
    notes, showNotification, fetchMock, clientsStub, win,
    push: async (payload: unknown) => {
      await Promise.all(
        (handlers.push(event({ data: { json: () => payload } })), waits.splice(0)),
      )
    },
    click: async (action: string, data: Record<string, unknown>) => {
      const notification = { close: vi.fn(), data }
      handlers.notificationclick(event({ action, notification }))
      await Promise.all(waits.splice(0))
      return notification
    },
  }
}

describe('service worker', () => {
  let sw: ReturnType<typeof load>
  beforeEach(() => { sw = load() })

  it('renders a legacy payload exactly as before', async () => {
    await sw.push({ title: 'T', body: 'B', url: '/x', tag: 'g' })
    expect(sw.showNotification).toHaveBeenCalledWith('T', {
      body: 'B', data: { url: '/x' }, icon: '/favicon.svg', tag: 'g',
    })
  })

  it('clear closes only the matching tag and shows nothing', async () => {
    const a: Note = { tag: 'perm:1', close: vi.fn() }
    const b: Note = { tag: 'perm:2', close: vi.fn() }
    sw.notes.push(a, b)
    await sw.push({ kind: 'clear', tag: 'perm:1' })
    expect(a.close).toHaveBeenCalled()
    expect(b.close).not.toHaveBeenCalled()
    expect(sw.showNotification).not.toHaveBeenCalled()
  })

  it('permission_needed shows Approve and Deny and stays until answered', async () => {
    await sw.push({
      kind: 'permission_needed', title: 'T', body: 'B', url: '/s/1', tag: 'perm:p1',
      sessionId: 's1', permId: 'p1',
    })
    const [, opts] = sw.showNotification.mock.calls[0] as unknown as [string, Record<string, unknown>]
    expect(opts.actions).toEqual([
      { action: 'allow', title: 'Approve' },
      { action: 'deny', title: 'Deny' },
    ])
    expect(opts.requireInteraction).toBe(true)
    expect(opts.data).toMatchObject({ url: '/s/1', sessionId: 's1', permId: 'p1' })
  })

  it('allow POSTs the decision to the permission endpoint', async () => {
    const n = await sw.click('allow', { url: '/s/1', sessionId: 's1', permId: 'p1' })
    expect(n.close).toHaveBeenCalled()
    expect(sw.fetchMock).toHaveBeenCalledWith('/api/sessions/s1/permissions/p1', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ decision: 'allow' }),
    })
    expect(sw.showNotification).not.toHaveBeenCalled()
    expect(sw.win.navigate).not.toHaveBeenCalled()
    expect(sw.clientsStub.openWindow).not.toHaveBeenCalled()
  })

  it.each([404, 409])('a %i answer shows "Already answered"', async (status) => {
    sw.fetchMock.mockResolvedValueOnce({ ok: false, status })
    await sw.click('deny', { url: '/s/1', sessionId: 's1', permId: 'p1' })
    expect(sw.showNotification).toHaveBeenCalledWith(
      'Already answered',
      expect.objectContaining({ data: { url: '/s/1' } }),
    )
  })

  it('a 403 keeps the open-ViberPit follow-up', async () => {
    sw.fetchMock.mockResolvedValueOnce({ ok: false, status: 403 })
    await sw.click('deny', { url: '/s/1', sessionId: 's1', permId: 'p1' })
    expect(sw.showNotification).toHaveBeenCalledWith(
      "Couldn't answer — open ViberPit",
      expect.objectContaining({ data: { url: '/s/1' } }),
    )
  })

  it('a clear without a tag is a no-op', async () => {
    const a: Note = { tag: 'perm:1', close: vi.fn() }
    sw.notes.push(a)
    await sw.push({ kind: 'clear' })
    expect(a.close).not.toHaveBeenCalled()
    expect(sw.showNotification).not.toHaveBeenCalled()
  })

  it('a network failure also shows the follow-up', async () => {
    sw.fetchMock.mockRejectedValueOnce(new Error('offline'))
    await sw.click('allow', { url: '/s/1', sessionId: 's1', permId: 'p1' })
    expect(sw.showNotification).toHaveBeenCalledWith(
      "Couldn't answer — open ViberPit",
      expect.anything(),
    )
  })

  it('a plain click still navigates and focuses', async () => {
    await sw.click('', { url: '/s/1' })
    expect(sw.fetchMock).not.toHaveBeenCalled()
    expect(sw.win.navigate).toHaveBeenCalledWith('/s/1')
    expect(sw.win.focus).toHaveBeenCalled()
  })
})
