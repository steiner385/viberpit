import { beforeEach, describe, expect, it, vi } from 'vitest'
import { toast } from 'sonner'
import { PILL_DURATION_MS, notify, shouldPill } from './notify'
import {
  __resetNotifyStoreForTests,
  registerBell,
  runAction,
  useNotifyEntries,
} from './notifyStore'
import { renderHook } from '@testing-library/react'

vi.mock('sonner', () => {
  const fn = Object.assign(vi.fn(() => 'x'), {
    success: vi.fn(),
    error: vi.fn(),
    warning: vi.fn(),
    dismiss: vi.fn(),
  })
  return { toast: fn }
})

const entries = () => renderHook(() => useNotifyEntries()).result.current
const lastOpts = (fn: unknown) => {
  const calls = (fn as ReturnType<typeof vi.fn>).mock.calls
  return calls[calls.length - 1][1] as Record<string, unknown>
}

beforeEach(() => {
  localStorage.clear()
  __resetNotifyStoreForTests()
  vi.clearAllMocks()
})

describe('shouldPill', () => {
  it.each([
    ['success', false],
    ['info', false],
    ['warning', false],
    ['error', true],
  ] as const)('%s -> %s', (kind, expected) => {
    expect(shouldPill(kind)).toBe(expected)
  })
  it('any kind with an action pills', () => {
    expect(shouldPill('info', { action: { label: 'x', onClick: () => {} } })).toBe(true)
  })
  it('pill: true pills', () => {
    expect(shouldPill('success', { pill: true })).toBe(true)
  })
})

describe('notify', () => {
  it('success records but does not call toast', () => {
    notify.success('saved')
    expect(toast.success).not.toHaveBeenCalled()
    expect(entries()[0]).toMatchObject({ kind: 'success', title: 'saved' })
  })

  it('error pills with 8000ms when a bell is mounted', () => {
    const off = registerBell()
    notify.error('bad')
    expect(PILL_DURATION_MS).toBe(8000)
    expect(lastOpts(toast.error).duration).toBe(8000)
    off()
  })

  it('error pills with Infinity when no bell is mounted', () => {
    notify.error('bad')
    expect(lastOpts(toast.error).duration).toBe(Infinity)
  })

  it('info and bare notify use plain toast, warning uses toast.warning', () => {
    notify.info('i', { pill: true })
    notify('bare', { pill: true })
    notify.warning('w', { pill: true })
    expect(toast).toHaveBeenCalledTimes(2)
    expect(toast.warning).toHaveBeenCalledTimes(1)
  })

  it('action pill: clicking the sonner action calls runAction once', async () => {
    const onClick = vi.fn()
    notify.info('go', { action: { label: 'Open', onClick } })
    const action = lastOpts(toast).action as { label: string; onClick: () => void }
    expect(action.label).toBe('Open')
    action.onClick()
    action.onClick()
    await Promise.resolve()
    expect(onClick).toHaveBeenCalledTimes(1)
    expect(entries()[0].actionDone).toBe(true)
  })

  it('onDismiss marks the entry seen', () => {
    notify.error('bad')
    const o = lastOpts(toast.error) as { onDismiss: () => void }
    expect(entries()[0].seen).toBe(false)
    o.onDismiss()
    expect(entries()[0].seen).toBe(true)
  })

  it('passes the same id to sonner and the store; honours a supplied id', () => {
    const id = notify.error('bad')
    expect(lastOpts(toast.error).id).toBe(id)
    expect(entries()[0].id).toBe(id)
    expect(notify.error('again', { id: 'fixed' })).toBe('fixed')
    expect(lastOpts(toast.error).id).toBe('fixed')
  })

  it('never gives the pill a description', () => {
    notify.error('bad', { description: 'detail', historyText: 'detail' })
    expect(lastOpts(toast.error)).not.toHaveProperty('description')
    expect(entries()[0].description).toBe('detail')
  })

  it('a failing action pills via toast.error (sonner click)', async () => {
    notify.info('go', { action: { label: 'Open', onClick: () => Promise.reject(new Error('boom')) } })
    const action = lastOpts(toast).action as { onClick: () => void }
    action.onClick()
    await vi.waitFor(() => expect(toast.error).toHaveBeenCalledTimes(1))
    expect(toast.error).toHaveBeenCalledWith('Open failed', expect.any(Object))
    expect(entries()[0]).toMatchObject({ kind: 'error', title: 'Open failed', historyText: 'boom' })
  })

  it('a failing action pills via toast.error (store runAction)', async () => {
    const id = notify.info('go', { action: { label: 'Open', onClick: () => { throw new Error('bang') } } })
    await runAction(id)
    expect(toast.error).toHaveBeenCalledWith('Open failed', expect.any(Object))
    expect(entries().find((e) => e.id === id)?.actionDone).toBe(true)
  })
})
