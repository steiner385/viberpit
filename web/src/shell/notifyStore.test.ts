import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, renderHook } from '@testing-library/react'
import {
  NOTIFY_HISTORY_CAP,
  NOTIFY_STORAGE_KEY,
  __resetNotifyStoreForTests,
  clearAll,
  isBellMounted,
  markAllSeen,
  markSeen,
  registerBell,
  runAction,
  upsertEntry,
  useNotifyEntries,
  useUnseenSummary,
} from './notifyStore'

beforeEach(() => {
  localStorage.clear()
  __resetNotifyStoreForTests()
})
afterEach(() => vi.restoreAllMocks())

const entries = () => renderHook(() => useNotifyEntries()).result.current

describe('notifyStore', () => {
  it('caps history at 50, newest first', () => {
    for (let i = 0; i <= NOTIFY_HISTORY_CAP; i++) {
      upsertEntry({ id: `i${i}`, kind: 'info', title: `n${i}` })
    }
    const list = entries()
    expect(list).toHaveLength(NOTIFY_HISTORY_CAP)
    expect(list[0].title).toBe('n50')
  })

  it('upsert with existing id replaces, moves to top, resets seen', () => {
    upsertEntry({ id: 'a', kind: 'info', title: 'first' })
    upsertEntry({ id: 'b', kind: 'info', title: 'second' })
    markAllSeen()
    upsertEntry({ id: 'a', kind: 'success', title: 'first v2' })
    const list = entries()
    expect(list).toHaveLength(2)
    expect(list[0]).toMatchObject({ id: 'a', title: 'first v2', kind: 'success', seen: false })
    expect(list[1].seen).toBe(true)
  })

  it('runAction fires once then marks actionDone', async () => {
    const onClick = vi.fn()
    upsertEntry({ id: 'a', kind: 'info', title: 't', action: { label: 'Go', onClick } })
    await runAction('a')
    await runAction('a')
    expect(onClick).toHaveBeenCalledTimes(1)
    expect(entries()[0].actionDone).toBe(true)
  })

  it('persists without callbacks or ReactNode descriptions', () => {
    upsertEntry({
      id: 'a',
      kind: 'info',
      title: 't',
      description: { type: 'span' } as unknown as React.ReactNode,
      historyText: 'refs',
      action: { label: 'Open', onClick: () => {} },
    })
    const stored = JSON.parse(localStorage.getItem(NOTIFY_STORAGE_KEY) ?? '[]')
    expect(stored[0]).toMatchObject({ actionLabel: 'Open', historyText: 'refs' })
    expect(stored[0]).not.toHaveProperty('action')
    expect(stored[0]).not.toHaveProperty('description')
  })

  it('hydrates text-only entries', () => {
    localStorage.setItem(
      NOTIFY_STORAGE_KEY,
      JSON.stringify([
        { id: 'a', kind: 'warning', title: 'old', actionLabel: 'Open', at: 1, seen: true },
      ]),
    )
    __resetNotifyStoreForTests({ rehydrate: true })
    const list = entries()
    expect(list).toHaveLength(1)
    expect(list[0].title).toBe('old')
    expect(list[0].action).toBeUndefined()
  })

  it('drops persisted entries with a bad kind, a missing/NaN at, or a non-boolean seen', () => {
    const ok = { id: 'ok', kind: 'info', title: 'fine', at: 1, seen: false }
    localStorage.setItem(
      NOTIFY_STORAGE_KEY,
      JSON.stringify([
        { ...ok, id: 'bad-kind', kind: 'fatal' },
        { ...ok, id: 'no-at', at: undefined },
        { ...ok, id: 'nan-at', at: null },
        { ...ok, id: 'bad-seen', seen: 'no' },
        null,
        ok,
      ]),
    )
    __resetNotifyStoreForTests({ rehydrate: true })
    expect(entries().map((e) => e.id)).toEqual(['ok'])
  })

  it('survives getItem throwing', () => {
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new Error('denied')
    })
    __resetNotifyStoreForTests({ rehydrate: true })
    expect(entries()).toEqual([])
  })

  it('survives corrupt storage', () => {
    localStorage.setItem(NOTIFY_STORAGE_KEY, '{not json')
    __resetNotifyStoreForTests({ rehydrate: true })
    expect(entries()).toEqual([])
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new Error('quota')
    })
    upsertEntry({ id: 'a', kind: 'info', title: 'still here' })
    expect(entries()[0].title).toBe('still here')
  })

  it('unseen summary', () => {
    upsertEntry({ id: 'a', kind: 'error', title: 'bad' })
    upsertEntry({ id: 'b', kind: 'info', title: 'ok' })
    const { result } = renderHook(() => useUnseenSummary())
    expect(result.current).toEqual({ count: 2, hasError: true })
    act(() => markSeen('b'))
    expect(result.current).toEqual({ count: 1, hasError: true })
    act(() => markSeen('a'))
    expect(result.current).toEqual({ count: 0, hasError: false })
    act(() => upsertEntry({ id: 'c', kind: 'error', title: 'again' }))
    act(() => markAllSeen())
    expect(result.current).toEqual({ count: 0, hasError: false })
  })

  it('clearAll empties history', () => {
    upsertEntry({ id: 'a', kind: 'info', title: 't' })
    clearAll()
    expect(entries()).toEqual([])
  })

  it('bell registration is ref-counted', () => {
    expect(isBellMounted()).toBe(false)
    const a = registerBell()
    const b = registerBell()
    a()
    expect(isBellMounted()).toBe(true)
    b()
    expect(isBellMounted()).toBe(false)
  })
})
