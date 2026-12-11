import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { notify } from '@/shell/notify'
import { useConfig, useEngineOffers, useSessions } from '@/api/hooks'
import type { Session } from '@/api/types'
import { uploadAttachmentFile, type Attachment } from '@/features/sessions/composer/useImageAttachments'
import { seedSessionDraft } from '@/features/sessions/composer/useSessionDraft'
import type { ComposerAttach } from '@/features/sessions/composer/Composer'
import { useOpenSessionId } from '@/shell/openSessionId'
import { useComposerAttachRegistration } from '@/shell/sessionGestures'
import { resetBridgeForTests } from './bridge'
import { resetCapabilitiesForTests } from './capabilities'
import NativeHost from './NativeHost'

vi.mock('@/shell/notify', async () => (await import('@/test/mockNotify')).notifyModuleMock())
vi.mock('@/api/hooks', () => ({ useConfig: vi.fn(), useEngineOffers: vi.fn(), useSessions: vi.fn() }))
vi.mock('./useDeviceTokenHandshake', () => ({ useDeviceTokenHandshake: () => {}, requestDeviceTokenHandshake: () => {} }))
vi.mock('@/shell/openSessionId', () => ({ useOpenSessionId: vi.fn() }))
vi.mock('@/shell/sessionGestures', () => ({ useComposerAttachRegistration: vi.fn() }))
vi.mock('@/features/sessions/composer/useImageAttachments', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/features/sessions/composer/useImageAttachments')>()),
  uploadAttachmentFile: vi.fn(),
}))

// ── a fake Android shell behind the real bridge ────────────────────────────────

type Handler = (...args: string[]) => unknown
let handlers: Record<string, Handler>
let port: { postMessage: (raw: string) => void; onmessage: ((e: { data: unknown }) => void) | null }
const calls: { method: string; args: string[] }[] = []
const called = (method: string) => calls.filter((c) => c.method === method)

function installShell() {
  calls.length = 0
  port = {
    onmessage: null,
    postMessage: (raw: string) => {
      const { id, method, args } = JSON.parse(raw) as { id: number; method: string; args: string[] }
      calls.push({ method, args })
      void Promise.resolve()
        .then(() => (handlers[method] ?? (() => null))(...args))
        .then(
          (result) => port.onmessage?.({ data: JSON.stringify({ id, result }) }),
          (err: unknown) => port.onmessage?.({ data: JSON.stringify({ id, error: String(err) }) }),
        )
    },
  }
  ;(window as unknown as Record<string, unknown>).ViberPitAndroid = port
}

const push = (method: string) => act(() => { port.onmessage?.({ data: JSON.stringify({ method, args: [] }) }) })

const b64 = (bytes: number[]) => btoa(String.fromCharCode(...bytes))

function share(over: Record<string, unknown> = {}) {
  return JSON.stringify({ id: 'sh1', text: 'https://example.com', files: [{ name: 'a.png', mime: 'image/png', size: 3 }], ...over })
}

/** `readShareChunk` serving three bytes per file, then EOF. */
const chunks: Handler = (_id, _i, offset) => (offset === '0' ? b64([1, 2, 3]) : '')

// ── app fakes ───────────────────────────────────────────────────────────────────

const sess = (id: string, over: Partial<Session> = {}) =>
  ({ id, name: `Session ${id}`, status: 'idle', engine: 'claude_code', createdAt: '2026-12-01T00:00:00Z',
    updatedAt: '2026-12-01T00:00:00Z', accountName: 'a', engineSessionId: null, ...over }) as Session

let attach: { current: ComposerAttach | null }
const addShared = vi.fn<(text: string, refs: unknown[]) => number>(() => 0)

function LocationProbe() {
  return <div data-testid="location">{useLocation().pathname}</div>
}

function renderHost(onShareToNewSession = vi.fn()) {
  render(
    <MemoryRouter initialEntries={['/sessions']}>
      <NativeHost onShareToNewSession={onShareToNewSession} />
      <LocationProbe />
    </MemoryRouter>,
  )
  return onShareToNewSession
}

let uploads = 0
beforeEach(() => {
  vi.clearAllMocks()
  // jsdom lacks object URLs
  URL.createObjectURL = vi.fn(() => 'blob:thumb')
  URL.revokeObjectURL = vi.fn()
  localStorage.clear()
  resetBridgeForTests()
  resetCapabilitiesForTests()
  handlers = {
    capabilities: () => '["share"]',
    pendingShare: () => share(),
    readShareChunk: chunks,
    finishShare: () => null,
  }
  installShell()
  vi.mocked(useConfig).mockReturnValue({ data: { nativeApp: { apiLevel: 1, deviceTokens: true, deviceTokenMaxDays: 90, share: true } } } as unknown as ReturnType<typeof useConfig>)
  vi.mocked(useEngineOffers).mockReturnValue([])
  vi.mocked(useSessions).mockReturnValue({ data: [
    sess('old', { updatedAt: '2026-11-01T00:00:00Z' }),
    sess('new', { updatedAt: '2026-12-02T00:00:00Z', engine: 'codex' }),
    sess('ask', { status: 'waiting_question', updatedAt: '2026-10-01T00:00:00Z' }),
    sess('gone', { status: 'ended' }),
  ] } as unknown as ReturnType<typeof useSessions>)
  vi.mocked(useOpenSessionId).mockReturnValue(null)
  attach = { current: null }
  vi.mocked(useComposerAttachRegistration).mockReturnValue(attach as React.RefObject<ComposerAttach | null>)
  uploads = 0
  vi.mocked(uploadAttachmentFile).mockImplementation(async (file: File) =>
    ({ key: `k${uploads}`, id: `att${++uploads}`, mime: file.type, name: file.name, previewUrl: '' }) as Attachment)
})

afterEach(() => {
  delete (window as unknown as Record<string, unknown>).ViberPitAndroid
  resetBridgeForTests()
})

const sheet = () => screen.findByRole('dialog', { name: 'Share to ViberPit' })

describe('ShareHost', () => {
  it('never pulls without the "share" capability', async () => {
    handlers.capabilities = () => '["voice"]'
    renderHost()
    await waitFor(() => expect(called('capabilities')).toHaveLength(1))
    await act(async () => {})
    expect(called('pendingShare')).toHaveLength(0)
  })

  it('never pulls when the server does not serve shares', async () => {
    vi.mocked(useConfig).mockReturnValue({ data: { nativeApp: { apiLevel: 1, deviceTokens: true, deviceTokenMaxDays: 90 } } } as unknown as ReturnType<typeof useConfig>)
    renderHost()
    await act(async () => {})
    expect(called('pendingShare')).toHaveLength(0)
  })

  it('renders nothing for "null"', async () => {
    handlers.pendingShare = () => 'null'
    renderHost()
    await waitFor(() => expect(called('pendingShare')).toHaveLength(1))
    await act(async () => {})
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(called('finishShare')).toHaveLength(0)
  })

  it('shows the sheet for a valid share, the targets needs-you first then newest', async () => {
    renderHost()
    await sheet()
    expect(screen.getByTestId('share-text')).toHaveTextContent('https://example.com')
    expect(screen.getByText('1 image')).toBeInTheDocument()
    const names = screen.getAllByRole('button').map((b) => b.textContent)
    expect(names.filter((n) => n?.startsWith('Session '))).toEqual(['Session askNeeds you', 'Session new', 'Session old'])
  })

  it('New session: uploads, hands the refs to onShareToNewSession, then finishes once', async () => {
    const onNew = renderHost()
    await userEvent.click(await screen.findByRole('button', { name: 'New session' }))
    await waitFor(() => expect(onNew).toHaveBeenCalledWith('https://example.com', [{ id: 'att1', mime: 'image/png', name: 'a.png' }]))
    await waitFor(() => expect(called('finishShare')).toEqual([{ method: 'finishShare', args: ['sh1'] }]))
    expect(vi.mocked(uploadAttachmentFile).mock.calls[0][1]).toEqual({ engine: 'claude_code' })
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('the open session: adds to its live composer without navigating, toasting refusals', async () => {
    vi.mocked(useOpenSessionId).mockReturnValue('old')
    addShared.mockReturnValue(2)
    attach.current = { addShared } as unknown as ComposerAttach
    renderHost()
    await userEvent.click(await screen.findByRole('button', { name: 'Session old' }))
    await waitFor(() => expect(addShared).toHaveBeenCalledWith('https://example.com', [{ id: 'att1', mime: 'image/png', name: 'a.png' }]))
    expect(screen.getByTestId('location')).toHaveTextContent('/sessions')
    expect(vi.mocked(notify.warning).mock.calls[0][0]).toMatch(/2 files not attached/)
    await waitFor(() => expect(called('finishShare')).toHaveLength(1))
  })

  it('another session: merges into its stored draft and navigates there, with its engine', async () => {
    seedSessionDraft('new', 'my draft', [{ id: 'mine', mime: 'image/png', name: 'mine.png' }])
    renderHost()
    await userEvent.click(await screen.findByRole('button', { name: 'Session new' }))
    await waitFor(() => expect(screen.getByTestId('location')).toHaveTextContent('/sessions/new'))
    const stored = JSON.parse(localStorage.getItem('viberpit.draft.new')!) as { text: string; attachments: { id: string }[] }
    expect(stored.text).toBe('my draft\n\nhttps://example.com')
    expect(stored.attachments.map((a) => a.id)).toEqual(['mine', 'att1'])
    expect(vi.mocked(uploadAttachmentFile).mock.calls[0][1]).toEqual({ engine: 'codex' })
    await waitFor(() => expect(called('finishShare')).toHaveLength(1))
  })

  it('another session: toasts what the draft cap refused', async () => {
    seedSessionDraft('new', '', Array.from({ length: 5 }, (_, i) => ({ id: `m${i}`, mime: 'image/png', name: `m${i}.png` })))
    renderHost()
    await userEvent.click(await screen.findByRole('button', { name: 'Session new' }))
    await waitFor(() => expect(notify.warning).toHaveBeenCalledTimes(1))
    expect(vi.mocked(notify.warning).mock.calls[0][0]).toMatch(/1 file not attached/)
  })

  it('Cancel finishes the share without uploading', async () => {
    renderHost()
    await userEvent.click(await screen.findByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(called('finishShare')).toHaveLength(1))
    expect(uploadAttachmentFile).not.toHaveBeenCalled()
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it.each([
    ['a malformed share', JSON.stringify({ id: 'sh1', text: 42, files: [] })],
    ['six files', share({ files: Array.from({ length: 6 }, () => ({ name: 'a.png', mime: 'image/png', size: 3 })) })],
    ['seven files', share({ files: Array.from({ length: 7 }, () => ({ name: 'a.png', mime: 'image/png', size: 3 })) })],
    ['over-long text', share({ text: 'x'.repeat(100001) })],
  ])('%s is finished and never shown', async (_label, raw) => {
    handlers.pendingShare = () => raw
    renderHost()
    await waitFor(() => expect(called('finishShare')).toEqual([{ method: 'finishShare', args: ['sh1'] }]))
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('unparseable JSON shows nothing', async () => {
    handlers.pendingShare = () => '{not json'
    renderHost()
    await waitFor(() => expect(called('pendingShare')).toHaveLength(1))
    await act(async () => {})
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('two shareReady nudges in a row make one pull', async () => {
    handlers.pendingShare = () => 'null'
    renderHost()
    await waitFor(() => expect(called('pendingShare')).toHaveLength(1))
    await act(async () => {})
    let release!: (v: string) => void
    handlers.pendingShare = () => new Promise<string>((r) => { release = r })
    await push('shareReady')
    await push('shareReady')
    await waitFor(() => expect(called('pendingShare')).toHaveLength(2))
    await act(async () => { release(share()) })
    await sheet()
    expect(called('pendingShare')).toHaveLength(2)
  })

  it('pulls again when the page becomes visible', async () => {
    handlers.pendingShare = () => 'null'
    renderHost()
    await waitFor(() => expect(called('pendingShare')).toHaveLength(1))
    await act(async () => {})
    handlers.pendingShare = () => share()
    await act(async () => { document.dispatchEvent(new Event('visibilitychange')) })
    await sheet()
  })

  it('renders shared markup as text', async () => {
    handlers.pendingShare = () => share({ text: '<img src=x onerror="alert(1)">' })
    renderHost()
    await sheet()
    expect(screen.getByTestId('share-text').textContent).toBe('<img src=x onerror="alert(1)">')
    expect(document.querySelector('img[src="x"]')).toBeNull()
  })

  it('a file that cannot be read is reported, and Continue routes the rest', async () => {
    handlers.pendingShare = () => share({ files: [{ name: 'a.png', mime: 'image/png', size: 3 }, { name: 'b.png', mime: 'image/png', size: 9 }] })
    const onNew = renderHost()
    await userEvent.click(await screen.findByRole('button', { name: 'New session' }))
    expect(await screen.findByText("1 image couldn't be uploaded")).toBeInTheDocument()
    expect(onNew).not.toHaveBeenCalled()
    await userEvent.click(screen.getByRole('button', { name: 'Continue' }))
    await waitFor(() => expect(onNew).toHaveBeenCalledWith('https://example.com', [{ id: 'att1', mime: 'image/png', name: 'a.png' }]))
    await waitFor(() => expect(called('finishShare')).toHaveLength(1))
  })

  it('a failed upload is reported too', async () => {
    vi.mocked(uploadAttachmentFile).mockResolvedValueOnce({ key: 'k', mime: 'image/png', name: 'a.png', previewUrl: '', error: 'Upload failed' })
    renderHost()
    await userEvent.click(await screen.findByRole('button', { name: 'New session' }))
    expect(await screen.findByText("1 image couldn't be uploaded")).toBeInTheDocument()
  })

  it('a failure while routing leaves the share pending', async () => {
    const onNew = vi.fn(() => { throw new Error('boom') })
    renderHost(onNew)
    await userEvent.click(await screen.findByRole('button', { name: 'New session' }))
    await waitFor(() => expect(onNew).toHaveBeenCalled())
    await act(async () => {})
    expect(called('finishShare')).toHaveLength(0)
  })

  it('a routed share whose finishShare failed is never shown again, and finishing is retried', async () => {
    handlers.finishShare = () => { throw new Error('shell busy') }
    const onNew = renderHost()
    await userEvent.click(await screen.findByRole('button', { name: 'New session' }))
    await waitFor(() => expect(called('finishShare')).toHaveLength(1))
    handlers.finishShare = () => null
    await act(async () => { document.dispatchEvent(new Event('visibilitychange')) })
    await waitFor(() => expect(called('finishShare')).toHaveLength(2))
    expect(called('finishShare')[1].args).toEqual(['sh1'])
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(onNew).toHaveBeenCalledTimes(1)
    expect(uploadAttachmentFile).toHaveBeenCalledTimes(1)
  })

  it('a nudge while a choice is uploading is not dropped: it pulls once the choice is done', async () => {
    let release!: (a: Attachment) => void
    vi.mocked(uploadAttachmentFile).mockImplementationOnce(() => new Promise<Attachment>((r) => { release = r }))
    renderHost()
    await userEvent.click(await screen.findByRole('button', { name: 'New session' }))
    await waitFor(() => expect(uploadAttachmentFile).toHaveBeenCalled())
    await push('shareReady')
    expect(called('pendingShare')).toHaveLength(1)
    handlers.pendingShare = () => share({ id: 'sh2', text: 'second' })
    await act(async () => { release({ key: 'k', id: 'att1', mime: 'image/png', name: 'a.png', previewUrl: '' }) })
    await waitFor(() => expect(called('pendingShare')).toHaveLength(2))
    await waitFor(() => expect(screen.getByTestId('share-text')).toHaveTextContent('second'))
  })

  it('dismissing hides the sheet without finishing; a visibility pull keeps it hidden, a nudge reopens it', async () => {
    renderHost()
    await sheet()
    await userEvent.keyboard('{Escape}')
    expect(screen.queryByRole('dialog')).toBeNull()
    await act(async () => { document.dispatchEvent(new Event('visibilitychange')) })
    await waitFor(() => expect(called('pendingShare')).toHaveLength(2))
    await act(async () => {})
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(called('finishShare')).toHaveLength(0)
    await push('shareReady')
    await sheet()
  })
})
