import { createRef } from 'react'
import { act, render, screen, fireEvent } from '@testing-library/react'
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { storageKey } from '@/lib/storageKey'
import { Composer, type ComposerAttach } from './Composer'
import { MAX_IMAGES } from './useImageAttachments'

const DRAFT_KEY = storageKey('draft.s1')

// Composer looks up the session's engine (for attachment gating) via the
// sessions list cache; no test here passes a sessionId that resolves, so an
// empty list keeps `engine` undefined (unrestricted) for every case.
vi.mock('@/api/hooks', () => ({ useSessions: () => ({ data: [] }) }))

beforeEach(() => {
  localStorage.clear()
  URL.createObjectURL = vi.fn(() => 'blob:p')
  URL.revokeObjectURL = vi.fn()
})

describe('Composer draft persistence', () => {
  it('hydrates the textarea from a saved draft', () => {
    localStorage.setItem(DRAFT_KEY, JSON.stringify({ text: 'saved draft', attachments: [] }))
    render(<Composer status={{ state: 'idle', count: 0 }} sessionId="s1"
      onPrompt={() => {}} onInterrupt={() => {}} />)
    expect((screen.getByLabelText('Message') as HTMLTextAreaElement).value).toBe('saved draft')
  })

  it('persists typed text to localStorage', () => {
    render(<Composer status={{ state: 'idle', count: 0 }} sessionId="s1"
      onPrompt={() => {}} onInterrupt={() => {}} />)
    fireEvent.change(screen.getByLabelText('Message'), { target: { value: 'work in progress' } })
    expect(JSON.parse(localStorage.getItem(DRAFT_KEY)!).text).toBe('work in progress')
  })

  it('clears the draft on send', () => {
    localStorage.setItem(DRAFT_KEY, JSON.stringify({ text: 'hello', attachments: [] }))
    const onPrompt = vi.fn()
    render(<Composer status={{ state: 'idle', count: 0 }} sessionId="s1"
      onPrompt={onPrompt} onInterrupt={() => {}} />)
    fireEvent.click(screen.getByLabelText('Send message'))
    expect(onPrompt).toHaveBeenCalledWith('hello', [])
    expect(localStorage.getItem(DRAFT_KEY)).toBeNull()
  })
})

describe('ComposerAttach.addShared', () => {
  it('appends shared text after the draft, shows the chips, and refuses past MAX_IMAGES', () => {
    localStorage.setItem(DRAFT_KEY, JSON.stringify({
      text: 'my draft', attachments: [{ id: 'held', mime: 'image/png', name: 'held.png' }] }))
    const attachRef = createRef<ComposerAttach>()
    render(<Composer status={{ state: 'idle', count: 0 }} sessionId="s1" attachRef={attachRef}
      onPrompt={() => {}} onInterrupt={() => {}} />)
    const shared = Array.from({ length: MAX_IMAGES }, (_, i) => ({ id: `s${i}`, mime: 'image/png', name: `s${i}.png` }))
    let refused = -1
    act(() => { refused = attachRef.current!.addShared('https://example.com', shared) })
    expect(refused).toBe(1)
    const box = screen.getByLabelText('Message') as HTMLTextAreaElement
    expect(box.value).toBe('my draft\n\nhttps://example.com')
    expect(box).toHaveFocus()
    expect(screen.getByAltText('held.png')).toBeInTheDocument()
    expect(screen.getByAltText('s0.png')).toHaveAttribute('src', '/api/attachments/s0')
    expect(screen.queryByAltText(`s${MAX_IMAGES - 1}.png`)).toBeNull()
    expect(JSON.parse(localStorage.getItem(DRAFT_KEY)!).attachments).toHaveLength(MAX_IMAGES)
  })
})
