import { describe, it, expect, vi, beforeEach } from 'vitest'
import { renderHook, waitFor, act } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import * as React from 'react'

const get = vi.hoisted(() => vi.fn())
vi.mock('./client', async (orig) => ({ ...(await orig<typeof import('./client')>()), api: { get, post: vi.fn() } }))

import { useAccountParity, useRefreshAccountParity } from './hooks'

const M0 = { accounts: ['a'], rows: [] }
const M1 = { accounts: ['a', 'b'], rows: [] }

beforeEach(() => get.mockReset())

describe('parity hooks', () => {
  it('Refresh requests refresh=true once per call; plain reads and refetches use refresh=false', async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const wrapper = ({ children }: { children: React.ReactNode }) =>
      React.createElement(QueryClientProvider, { client: qc }, children)
    get.mockResolvedValue(M0)
    const { result } = renderHook(() => ({ q: useAccountParity(), r: useRefreshAccountParity() }), { wrapper })
    await waitFor(() => expect(result.current.q.data).toEqual(M0))
    expect(get).toHaveBeenLastCalledWith('/library/parity?refresh=false')

    get.mockResolvedValue(M1)
    await act(() => result.current.r.mutateAsync())
    expect(get).toHaveBeenLastCalledWith('/library/parity?refresh=true')
    await waitFor(() => expect(result.current.q.data).toEqual(M1))

    await act(() => result.current.q.refetch())
    expect(get).toHaveBeenLastCalledWith('/library/parity?refresh=false')

    await act(() => result.current.r.mutateAsync())
    expect(get).toHaveBeenLastCalledWith('/library/parity?refresh=true')
    expect(get.mock.calls.filter(([u]) => u.endsWith('true'))).toHaveLength(2)
  })
})
