import { renderHook, act } from '@testing-library/react'
import { describe, it, expect, beforeEach } from 'vitest'
import { storageKey } from '@/lib/storageKey'
import { appendShared, replaceSessionDraft, seedSessionDraft, useSessionDraft } from './useSessionDraft'
import { MAX_IMAGES } from './useImageAttachments'

const KEY = storageKey('draft.s1')
const LEGACY_KEY = 'ccswitch:draft:s1'

beforeEach(() => localStorage.clear())

describe('useSessionDraft', () => {
  it('reads an existing draft on mount', () => {
    localStorage.setItem(KEY, JSON.stringify({ text: 'hi', attachments: [{ id: 'a', mime: 'image/png', name: 's.png' }] }))
    const { result } = renderHook(() => useSessionDraft('s1'))
    expect(result.current.initial.text).toBe('hi')
    expect(result.current.initial.attachments[0].id).toBe('a')
  })

  it('save() round-trips and clear() removes the key', () => {
    const { result } = renderHook(() => useSessionDraft('s1'))
    act(() => result.current.save({ text: 'draft', attachments: [] }))
    expect(JSON.parse(localStorage.getItem(KEY)!).text).toBe('draft')
    act(() => result.current.clear())
    expect(localStorage.getItem(KEY)).toBeNull()
  })

  it('save() of an empty draft removes the key', () => {
    localStorage.setItem(KEY, JSON.stringify({ text: 'old', attachments: [] }))
    const { result } = renderHook(() => useSessionDraft('s1'))
    act(() => result.current.save({ text: '', attachments: [] }))
    expect(localStorage.getItem(KEY)).toBeNull()
  })

  it('no sessionId is a no-op (empty initial, no writes)', () => {
    const { result } = renderHook(() => useSessionDraft(undefined))
    expect(result.current.initial).toEqual({ text: '', attachments: [] })
    act(() => result.current.save({ text: 'x', attachments: [] }))
    expect(localStorage.length).toBe(0)
  })

  it('migrates the legacy ccswitch:draft:<id> key once, per session id', () => {
    localStorage.setItem(LEGACY_KEY, JSON.stringify({ text: 'legacy draft', attachments: [] }))
    const { result } = renderHook(() => useSessionDraft('s1'))
    expect(result.current.initial.text).toBe('legacy draft')
    expect(JSON.parse(localStorage.getItem(KEY)!).text).toBe('legacy draft')
    expect(localStorage.getItem(LEGACY_KEY)).toBeNull()
  })
})

const att = (id: string) => ({ id, mime: 'image/png', name: `${id}.png` })
const stored = () => JSON.parse(localStorage.getItem(KEY)!)

describe('appendShared', () => {
  it('takes the shared text as is into an empty draft', () => {
    expect(appendShared('', 'x')).toBe('x')
    expect(appendShared('  \n', 'x')).toBe('x')
  })
  it('adds it after a blank line, trailing whitespace trimmed', () => {
    expect(appendShared('hi  \n', 'x')).toBe('hi\n\nx')
  })
  it('leaves the draft untouched when the share has no text', () => {
    expect(appendShared('hi', '')).toBe('hi')
  })
})

describe('seedSessionDraft', () => {
  it('writes the draft of a session with none (a fork)', () => {
    seedSessionDraft('s1', 'forked')
    expect(stored()).toEqual({ text: 'forked', attachments: [] })
  })

  it('merges into a stored draft: text after a blank line, attachments de-duplicated', () => {
    localStorage.setItem(KEY, JSON.stringify({ text: 'a', attachments: [att('A')] }))
    expect(seedSessionDraft('s1', 'b', [att('A'), att('B')])).toBe(0)
    expect(stored()).toEqual({ text: 'a\n\nb', attachments: [att('A'), att('B')] })
  })

  it('caps the attachments at MAX_IMAGES and returns how many it refused', () => {
    localStorage.setItem(KEY, JSON.stringify({ text: 'a', attachments: [att('A'), att('B')] }))
    const shared = ['C', 'D', 'E', 'F', 'G'].map(att)
    expect(seedSessionDraft('s1', 'b', shared)).toBe(2)
    expect(stored().attachments.map((a: { id: string }) => a.id)).toEqual(['A', 'B', 'C', 'D', 'E'])
    expect(stored().attachments).toHaveLength(MAX_IMAGES)
  })
})

describe('replaceSessionDraft', () => {
  it('replaces a stored draft outright (Edit & resend, after its warning)', () => {
    localStorage.setItem(KEY, JSON.stringify({ text: 'old', attachments: [att('A')] }))
    replaceSessionDraft('s1', 'new')
    expect(stored()).toEqual({ text: 'new', attachments: [] })
  })
})
