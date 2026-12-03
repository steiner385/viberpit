// The Sessions badge against a REAL QueryClient and the real hooks: a WS status
// frame patches the list in place, and the badge follows it at once — with no
// request to the server's summary (Plan 4 Task 1A review fix).
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { createElement, type ReactNode } from 'react'
import { act, renderHook, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { Session } from '@/api/types'

const get = vi.fn()
vi.mock('@/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/client')>()),
  api: { get: (path: string) => get(path), post: vi.fn(), put: vi.fn(), patch: vi.fn(), del: vi.fn() },
}))
vi.mock('@/lib/deployState', () => ({ useDeployState: () => ({ hasFailure: false, count: 0 }) }))

import { useNavBadges } from './useNavBadges'
import { SessionSocket } from '@/ws/client'

const LIST: Session[] = [{
  id: 's1', name: 's1', accountName: 'a', engine: 'claude_code', engineSessionId: null,
  status: 'in_progress', createdAt: '2026-12-01T00:00:00Z', prs: [],
}]
const attentionCalls = () => get.mock.calls.filter(([p]) => p === '/sessions/attention').length

describe('useNavBadges with live queries', () => {
  beforeEach(() => {
    get.mockReset()
    get.mockImplementation((path: string) => {
      if (path === '/sessions' || path.startsWith('/sessions?')) return Promise.resolve(LIST)
      if (path === '/sessions/attention') {
        return Promise.resolve({ needsYou: 0, working: 1, waiting: 0, onlyNeedsYouSessionId: null })
      }
      return Promise.resolve([])
    })
  })

  it('a WS patch to the list updates the badge immediately, without an attention fetch', async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const wrapper = ({ children }: { children: ReactNode }) => createElement(QueryClientProvider, { client: qc }, children)
    const { result } = renderHook(() => useNavBadges(), { wrapper })
    await waitFor(() => expect(attentionCalls()).toBe(1))
    await waitFor(() => expect(qc.getQueryData(['sessions', 'attention'])).toBeDefined())
    expect(result.current.sessions).toBeUndefined()

    // A later frame: the turn stopped on a permission card.
    await new Promise((r) => setTimeout(r, 5))
    const socket = new SessionSocket('/ws') as unknown as {
      setQueryClient: (q: QueryClient) => void; _handleInbound: (m: unknown) => void }
    socket.setQueryClient(qc)
    act(() => { socket._handleInbound({ type: 'status', sessionId: 's1', status: 'waiting_input' }) })

    // Next render tick (react-query batches observer notifications), not a fetch.
    await waitFor(() => expect(result.current.sessions).toEqual({ count: 1, attention: true }))
    expect(attentionCalls()).toBe(1)
  })
})
