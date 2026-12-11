/**
 * Verifies that the two fire-and-forget cancel mutations (useCancelReauth,
 * useCancelAddAccount) opt out of the global MutationCache.onError toast
 * via meta: { suppressErrorToast: true }.
 *
 * Strategy: build a fresh QueryClient wired identically to production
 * (MutationCache + handleMutationError), mock the api.post to reject, and
 * assert notify.error is NOT called for the cancel hooks — while a control
 * mutation WITHOUT the meta WOULD call it, proving the wiring works.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import React from 'react'
import { renderHook, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider, MutationCache, useMutation } from '@tanstack/react-query'
import { ApiRequestError } from '@/api/client'
import { handleMutationError } from '@/api/queryClient'
import {
  useCancelReauth, useCancelAddAccount,
  useCreateSession, useDispatchBacklogGroup, useConsolidate,
  useAdvanceInitiative, useCreateInitiative, useCreateProject, useSyncProject,
  useProposeMap, useClassify, useAcceptProposal, useRejectProposal, useDismissProposal,
} from './hooks'

// Mock the notify facade so notify.error is a spy we can assert on.
vi.mock('@/shell/notify', async () => (await import('@/test/mockNotify')).notifyModuleMock())
import { notify } from '@/shell/notify'

// Mock the api object so api.post rejects with an ApiRequestError.
vi.mock('@/api/client', () => ({
  ApiRequestError: class ApiRequestError extends Error {
    readonly status: number
    readonly body: Record<string, unknown>
    constructor(status: number, body: Record<string, unknown>) {
      super(`API error ${status}`)
      this.name = 'ApiRequestError'
      this.status = status
      this.body = body
    }
  },
  api: {
    post: vi.fn().mockRejectedValue(
      new (class ApiRequestError extends Error {
        readonly status = 500
        readonly body = { message: 'server error' }
        constructor() { super('API error 500'); this.name = 'ApiRequestError' }
      })()
    ),
    get: vi.fn(),
    put: vi.fn(),
    patch: vi.fn(),
    del: vi.fn(),
  },
}))

/** Build a fresh QueryClient wired the same way as production. */
function makeClient() {
  return new QueryClient({
    defaultOptions: { mutations: { retry: false } },
    mutationCache: new MutationCache({
      onError: (error, _variables, _onMutateResult, mutation) =>
        handleMutationError(error, mutation),
    }),
  })
}

function makeWrapper(client: QueryClient) {
  return function Wrapper({ children }: { children: React.ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>
  }
}

beforeEach(() => {
  vi.clearAllMocks()
})

describe('useCancelReauth — fire-and-forget cancel', () => {
  it('does NOT toast when the mutation rejects (suppressErrorToast meta)', async () => {
    const client = makeClient()
    const wrapper = makeWrapper(client)
    const { result } = renderHook(() => useCancelReauth(), { wrapper })

    result.current.mutate('work')
    await waitFor(() => expect(result.current.isError).toBe(true))

    expect(notify.error).not.toHaveBeenCalled()
  })
})

describe('useCancelAddAccount — fire-and-forget cancel', () => {
  it('does NOT toast when the mutation rejects (suppressErrorToast meta)', async () => {
    const client = makeClient()
    const wrapper = makeWrapper(client)
    const { result } = renderHook(() => useCancelAddAccount(), { wrapper })

    result.current.mutate()
    await waitFor(() => expect(result.current.isError).toBe(true))

    expect(notify.error).not.toHaveBeenCalled()
  })
})

/**
 * Mutations whose caller renders the failure INLINE (a dialog, a form, a panel
 * that stays on screen). Each opts out of the global toast so a failure is said
 * once, next to the control, instead of also as a toast over the page header.
 * Before this, every one of the PM hooks toasted twice — its own `onError` plus
 * the global handler.
 */
describe('inline-owned mutations opt out of the global error toast', () => {
  const cases: [string, () => { mutate: (v: never) => void; isError: boolean }][] = [
    ['useCreateSession', useCreateSession],
    ['useDispatchBacklogGroup', useDispatchBacklogGroup],
    ['useConsolidate', useConsolidate],
    ['useAdvanceInitiative', useAdvanceInitiative],
    ['useCreateInitiative', useCreateInitiative],
    ['useCreateProject', useCreateProject],
    ['useSyncProject', useSyncProject],
    ['useProposeMap', useProposeMap],
    ['useClassify', useClassify],
  ]

  it.each(cases)('%s rejects without toasting', async (_name, useHook) => {
    const client = makeClient()
    const wrapper = makeWrapper(client)
    const { result } = renderHook(() => useHook(), { wrapper })

    result.current.mutate({} as never)
    await waitFor(() => expect(result.current.isError).toBe(true))

    expect(notify.error).not.toHaveBeenCalled()
  })
})

/**
 * The optimistic triage mutations are the other half of the same rule. They
 * remove the row on `onMutate`, which unmounts the only place an inline error
 * could render, so each owns its failure message as a toast — and KEEPS the
 * `suppressErrorToast` meta so the global handler does not say it a second time.
 * Exactly one toast is the invariant: two means the meta was dropped, zero means
 * the hook's own onError was.
 */
describe('optimistic triage mutations toast exactly once', () => {
  const cases: [string, () => { mutate: (v: never) => void; isError: boolean }][] = [
    ['useAcceptProposal', () => useAcceptProposal()],
    ['useRejectProposal', () => useRejectProposal()],
    ['useDismissProposal', () => useDismissProposal()],
  ]

  it.each(cases)('%s toasts its own message and only its own', async (_name, useHook) => {
    const client = makeClient()
    const wrapper = makeWrapper(client)
    const { result } = renderHook(() => useHook(), { wrapper })

    result.current.mutate({ id: 'p1' } as never)
    await waitFor(() => expect(result.current.isError).toBe(true))

    expect(notify.error).toHaveBeenCalledTimes(1)
  })
})

describe('positive control — mutation WITHOUT suppressErrorToast meta', () => {
  it('DOES toast when a normal mutation rejects (proving the wiring works)', async () => {
    const client = makeClient()
    const wrapper = makeWrapper(client)

    // Inline hook that has no meta — should trigger the global toast.
    const { result } = renderHook(
      () =>
        useMutation<void, ApiRequestError, void>({
          mutationFn: () =>
            Promise.reject(new ApiRequestError(500, { message: 'server error' })),
          // No meta: no suppressErrorToast — global handler should fire.
        }),
      { wrapper },
    )

    result.current.mutate()
    await waitFor(() => expect(result.current.isError).toBe(true))

    expect(notify.error).toHaveBeenCalledTimes(1)
  })
})
