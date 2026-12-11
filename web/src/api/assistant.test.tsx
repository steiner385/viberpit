import { renderHook, waitFor } from '@testing-library/react'
import { describe, it, expect, vi } from 'vitest'
import { notify } from '@/shell/notify'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactNode } from 'react'

vi.mock('@/shell/notify', async () => (await import('@/test/mockNotify')).notifyModuleMock())
vi.mock('@/api/client', () => ({ api: { get: vi.fn(), post: vi.fn() } }))
import { api } from '@/api/client'
import {
  useAssistantFeedback, useAssistantHistory, useAssistantNoticeToasts, useAssistantSession, useAssistantStatus,
  useResetAssistant, useResumeAssistantSession,
} from './assistant'

const wrap = () => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return ({ children }: { children: ReactNode }) => <QueryClientProvider client={qc}>{children}</QueryClientProvider>
}

describe('assistant api', () => {
  it('reads status and creates a session', async () => {
    vi.mocked(api.get).mockResolvedValue({ enabled: true, sessionId: null, model: 'sonnet' })
    vi.mocked(api.post).mockResolvedValue({ id: 'a1', model: 'sonnet', state: 'created' })
    const wrapper = wrap()
    const { result } = renderHook(() => useAssistantStatus(), { wrapper })
    await waitFor(() => expect(result.current.data?.enabled).toBe(true))
    const m = renderHook(() => useAssistantSession(), { wrapper })
    const out = await m.result.current.mutateAsync({})
    expect(out.id).toBe('a1')
    expect(api.post).toHaveBeenCalledWith('/assistant/session', {})
  })

  // Regression: the hook forced `fresh` only on `mutateAsync`, so once the header
  // switched to `mutate` (#2759) "New chat" posted `{}` and the server handed back
  // the existing thread — the dialog closed and nothing changed.
  it.each(['mutate', 'mutateAsync'] as const)(
    'reset forces fresh via %s and invalidates status + history',
    async (method) => {
      vi.mocked(api.post).mockReset()
      vi.mocked(api.post).mockResolvedValue({ id: 'a2', model: 'sonnet', engine: 'claude_code', state: 'created' })
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      qc.setQueryData(['assistant', 'status'], { enabled: true, sessionId: 'a1', model: 'sonnet' })
      qc.setQueryData(['assistant', 'history'], [])
      const wrapper = ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={qc}>{children}</QueryClientProvider>
      )
      const { result } = renderHook(() => useResetAssistant(), { wrapper })
      if (method === 'mutate') result.current.mutate({})
      else await result.current.mutateAsync({})
      await waitFor(() => expect(api.post).toHaveBeenCalledWith('/assistant/session', { fresh: true }))
      await waitFor(() => {
        expect(qc.getQueryState(['assistant', 'status'])?.isInvalidated).toBe(true)
        // The thread a reset archives must show up in History.
        expect(qc.getQueryState(['assistant', 'history'])?.isInvalidated).toBe(true)
      })
    },
  )

  it('fetches history only while enabled', async () => {
    vi.mocked(api.get).mockResolvedValue([{ id: 'h1', snippet: 'fix the thing', archivedAt: '2026-09-17T00:00:00Z' }])
    const historyCalls = () => vi.mocked(api.get).mock.calls.filter((c) => c[0] === '/assistant/history').length
    const wrapper = wrap()
    const disabled = renderHook(() => useAssistantHistory(false), { wrapper })
    expect(disabled.result.current.fetchStatus).toBe('idle')
    expect(historyCalls()).toBe(0)

    const enabled = renderHook(() => useAssistantHistory(true), { wrapper })
    await waitFor(() => expect(enabled.result.current.data).toHaveLength(1))
    expect(historyCalls()).toBe(1)
    expect(enabled.result.current.data?.[0].id).toBe('h1')
  })

  it('resumes a thread and invalidates status + history', async () => {
    vi.mocked(api.post).mockResolvedValue({ id: 'h1', model: 'sonnet', engine: 'claude_code', state: 'resumed' })
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    qc.setQueryData(['assistant', 'status'], { enabled: true, sessionId: 'live1', model: 'sonnet' })
    qc.setQueryData(['assistant', 'history'], [{ id: 'h1', snippet: null, archivedAt: null }])
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    )
    const { result } = renderHook(() => useResumeAssistantSession(), { wrapper })
    const out = await result.current.mutateAsync('h1')
    expect(out.state).toBe('resumed')
    expect(api.post).toHaveBeenCalledWith('/assistant/session/h1/resume')
    await waitFor(() => {
      expect(qc.getQueryState(['assistant', 'status'])?.isInvalidated).toBe(true)
      expect(qc.getQueryState(['assistant', 'history'])?.isInvalidated).toBe(true)
    })
  })

  it('posts turn feedback with the exact body', async () => {
    vi.mocked(api.post).mockResolvedValue(undefined)
    const wrapper = wrap()
    const { result } = renderHook(() => useAssistantFeedback(), { wrapper })
    await result.current.mutateAsync({ sessionId: 'a1', turnId: 't1', vote: 'up' })
    expect(api.post).toHaveBeenCalledWith('/assistant/feedback', { sessionId: 'a1', turnId: 't1', vote: 'up' })
  })
})

describe('assistant notice toasts (#3183)', () => {
  const notice = { id: 'n1', kind: 'session_ended', title: 'Session finished', body: 'b',
    url: null, watchId: 'w1', createdAt: '2026-10-28T00:00:00Z', read: false }

  it('toasts an unread notice once while the drawer is closed', async () => {
    vi.mocked(notify.info).mockClear()
    vi.mocked(api.get).mockResolvedValue({ unread: 1, notices: [notice] })
    const { rerender } = renderHook(({ open }) => useAssistantNoticeToasts(open),
      { wrapper: wrap(), initialProps: { open: false } })
    await waitFor(() => expect(notify.info).toHaveBeenCalledTimes(1))
    rerender({ open: false })
    expect(notify.info).toHaveBeenCalledTimes(1)
  })

  it('stays quiet while the drawer is open — the attach replay shows it', async () => {
    vi.mocked(notify.info).mockClear()
    vi.mocked(api.get).mockResolvedValue({ unread: 1, notices: [notice] })
    renderHook(() => useAssistantNoticeToasts(true), { wrapper: wrap() })
    await waitFor(() => expect(api.get).toHaveBeenCalled())
    expect(notify.info).not.toHaveBeenCalled()
  })
})
