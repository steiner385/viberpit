// @vitest-environment node
import { describe, it, expect, vi, beforeEach } from 'vitest'
import type { Mutation } from '@tanstack/react-query'
import { ApiRequestError } from '@/api/client'
import {
  extractMutationErrorMessage,
  handleMutationError,
  shouldRetryQuery,
  queryClient,
  MUTATION_ERROR_FALLBACK,
  TRANSIENT_RETRY_LIMIT,
} from './queryClient'
import { clientLogger } from '@/obs/logger'

vi.mock('@/shell/notify', async () => (await import('@/test/mockNotify')).notifyModuleMock())
import { notify } from '@/shell/notify'

// Minimal stand-in for a TanStack Mutation — handleMutationError only reads options.meta.
function fakeMutation(meta?: Record<string, unknown>, mutationKey?: unknown[]) {
  return { options: { meta, mutationKey } } as unknown as Mutation<unknown, unknown, unknown>
}

beforeEach(() => {
  vi.clearAllMocks()
})

describe('extractMutationErrorMessage', () => {
  it('uses body.detail.message when present', () => {
    const err = new ApiRequestError(409, { detail: { code: 'resume_failed', message: 'Session could not be resumed.' } })
    expect(extractMutationErrorMessage(err)).toBe('Session could not be resumed.')
  })

  it('falls back to body.message when there is no detail.message', () => {
    const err = new ApiRequestError(400, { message: 'Bad request' })
    expect(extractMutationErrorMessage(err)).toBe('Bad request')
  })

  it('returns the fallback when an ApiRequestError carries no usable message', () => {
    const err = new ApiRequestError(500, {})
    expect(extractMutationErrorMessage(err)).toBe(MUTATION_ERROR_FALLBACK)
  })

  it('returns the fallback for a non-API error', () => {
    expect(extractMutationErrorMessage(new Error('network boom'))).toBe(MUTATION_ERROR_FALLBACK)
  })
})

describe('handleMutationError', () => {
  it('shows an error toast with the extracted message', () => {
    const err = new ApiRequestError(404, { detail: { code: 'not_found', message: 'Session not found' } })
    handleMutationError(err, fakeMutation())
    expect(notify.error).toHaveBeenCalledTimes(1)
    expect(notify.error).toHaveBeenCalledWith('Session not found', { id: undefined })
  })

  it('passes id "mutation:<JSON mutationKey>" when the mutation has a key, none otherwise', () => {
    const err = new ApiRequestError(404, { detail: { code: 'not_found', message: 'Session not found' } })
    handleMutationError(err, fakeMutation(undefined, ['sessions', 'archive']))
    expect(notify.error).toHaveBeenLastCalledWith('Session not found', { id: 'mutation:["sessions","archive"]' })
    handleMutationError(err, fakeMutation())
    const opts = vi.mocked(notify.error).mock.lastCall?.[1]
    expect(opts?.id).toBeUndefined()
  })

  it('does not toast when the mutation opts out via meta.suppressErrorToast', () => {
    const err = new ApiRequestError(404, { detail: { code: 'not_found', message: 'Session not found' } })
    handleMutationError(err, fakeMutation({ suppressErrorToast: true }))
    expect(notify.error).not.toHaveBeenCalled()
  })
})

describe('shouldRetryQuery', () => {
  it.each([502, 503, 504])('retries a transient %i up to the limit', (status) => {
    const err = new ApiRequestError(status, { detail: 'session daemon unavailable' })
    expect(shouldRetryQuery(0, err)).toBe(true)
    expect(shouldRetryQuery(TRANSIENT_RETRY_LIMIT - 1, err)).toBe(true)
    expect(shouldRetryQuery(TRANSIENT_RETRY_LIMIT, err)).toBe(false)
  })

  it('retries network-level failures (fetch rejects before any HTTP status)', () => {
    expect(shouldRetryQuery(0, new TypeError('Failed to fetch'))).toBe(true)
    expect(shouldRetryQuery(TRANSIENT_RETRY_LIMIT, new TypeError('Failed to fetch'))).toBe(false)
  })

  it.each([400, 401, 403, 404, 409, 422])('never retries a deterministic %i', (status) => {
    expect(shouldRetryQuery(0, new ApiRequestError(status, {}))).toBe(false)
  })

  it('never retries a 500 — internal errors are bugs, not blips', () => {
    expect(shouldRetryQuery(0, new ApiRequestError(500, {}))).toBe(false)
  })
})

describe('queryClient defaults', () => {
  it('wires shouldRetryQuery as the default query retry policy', () => {
    expect(queryClient.getDefaultOptions().queries?.retry).toBe(shouldRetryQuery)
  })
})

describe('handleMutationError forwarding', () => {
  it('forwards the error to the client logger', () => {
    const spy = vi.spyOn(clientLogger, 'error')
    const err = new ApiRequestError(500, { detail: { message: 'server fail' } })
    handleMutationError(err, { options: {} } as never)
    expect(spy).toHaveBeenCalledWith(expect.stringContaining('server fail'), expect.objectContaining({ stack: expect.any(String) }))
  })

  // The level decides whether Error Triage files a GitHub issue, so a deliberate
  // server refusal must never reach the logger at error/warn. See #2253.
  it.each([400, 403, 404, 409, 422, 499])('logs a deliberate %i refusal at info, not error', (status) => {
    const infoSpy = vi.spyOn(clientLogger, 'info')
    const errorSpy = vi.spyOn(clientLogger, 'error')
    const err = new ApiRequestError(status, { detail: { message: 'all accounts at/above usage ceiling' } })
    handleMutationError(err, fakeMutation())
    expect(infoSpy).toHaveBeenCalledWith(
      'mutation: all accounts at/above usage ceiling',
      expect.objectContaining({ stack: expect.any(String) }),
    )
    expect(errorSpy).not.toHaveBeenCalled()
  })

  it.each([500, 502, 503])('still logs a server-fault %i at error', (status) => {
    const infoSpy = vi.spyOn(clientLogger, 'info')
    const errorSpy = vi.spyOn(clientLogger, 'error')
    handleMutationError(new ApiRequestError(status, { detail: { message: 'server fail' } }), fakeMutation())
    expect(errorSpy).toHaveBeenCalledWith('mutation: server fail', expect.objectContaining({ stack: expect.any(String) }))
    expect(infoSpy).not.toHaveBeenCalled()
  })

  it('logs a non-ApiRequestError throw at error — that is a real client bug', () => {
    const infoSpy = vi.spyOn(clientLogger, 'info')
    const errorSpy = vi.spyOn(clientLogger, 'error')
    handleMutationError(new TypeError('Failed to fetch'), fakeMutation())
    expect(errorSpy).toHaveBeenCalledWith(`mutation: ${MUTATION_ERROR_FALLBACK}`, expect.objectContaining({ stack: expect.any(String) }))
    expect(infoSpy).not.toHaveBeenCalled()
  })

  it('still toasts a 4xx refusal — only the log level changes', () => {
    handleMutationError(new ApiRequestError(409, { detail: { message: 'all accounts at/above usage ceiling' } }), fakeMutation())
    expect(notify.error).toHaveBeenCalledWith('all accounts at/above usage ceiling', { id: undefined })
  })

  // A 503 with app.py's daemon_unavailable/daemon_outcome_unknown code is the deploy
  // restart window announcing itself on purpose, not a client defect. See #1949.
  it.each(['daemon_unavailable', 'daemon_outcome_unknown'])(
    'logs a 503 with code %s at info, not error',
    (code) => {
      const infoSpy = vi.spyOn(clientLogger, 'info')
      const errorSpy = vi.spyOn(clientLogger, 'error')
      const err = new ApiRequestError(503, { detail: 'System is restarting — session creation will be available shortly', code })
      handleMutationError(err, fakeMutation())
      expect(infoSpy).toHaveBeenCalledWith(
        expect.stringContaining('System is restarting'),
        expect.objectContaining({ stack: expect.any(String) }),
      )
      expect(errorSpy).not.toHaveBeenCalled()
    },
  )

  it('still logs a plain 503 with no recognized code at error', () => {
    const infoSpy = vi.spyOn(clientLogger, 'info')
    const errorSpy = vi.spyOn(clientLogger, 'error')
    handleMutationError(new ApiRequestError(503, { detail: { message: 'server fail' } }), fakeMutation())
    expect(errorSpy).toHaveBeenCalled()
    expect(infoSpy).not.toHaveBeenCalled()
  })

  it('still toasts a transient 503 outage — only the log level changes', () => {
    const err = new ApiRequestError(503, { detail: 'System is restarting — session creation will be available shortly', code: 'daemon_unavailable' })
    handleMutationError(err, fakeMutation())
    expect(notify.error).toHaveBeenCalledWith('System is restarting — session creation will be available shortly', { id: undefined })
  })
})
