import { fireEvent, render, screen } from '@testing-library/react'
import { describe, it, expect, vi } from 'vitest'
import { Composer } from './Composer'

// Composer looks up the session's engine (for attachment gating) via the
// sessions list cache; no test here passes a sessionId that resolves, so an
// empty list keeps `engine` undefined (unrestricted) for every case.
vi.mock('@/api/hooks', () => ({ useSessions: () => ({ data: [] }) }))

describe('Composer queued strip', () => {
  it('renders queued item text and image thumbnails', () => {
    render(<Composer
      status={{ state: 'working', count: 1 }}
      onPrompt={() => {}} onInterrupt={() => {}} onRequestSuggestions={() => Promise.resolve([])}
      queued={[{ text: 'analyze this', images: [{ url: '/api/attachments/a', mime: 'image/png', name: 's.png' }] }]}
    />)
    expect(screen.getByText('analyze this')).toBeTruthy()
    const img = screen.getByAltText('s.png') as HTMLImageElement
    expect(img.src).toContain('/api/attachments/a')
  })

  const queued = [{ text: 'first queued', images: [] }, { text: 'second queued', images: [] }]
  const sendNow = { name: 'Send queued prompt now (interrupt the current turn)' }

  it('Send now on a queued card sends that card, by its index', () => {
    const onSendQueuedNow = vi.fn()
    const onCancelQueued = vi.fn()
    render(<Composer
      status={{ state: 'working', count: 2 }}
      onPrompt={() => {}} onInterrupt={() => {}} queued={queued}
      onCancelQueued={onCancelQueued} onSendQueuedNow={onSendQueuedNow}
    />)
    const buttons = screen.getAllByRole('button', sendNow)
    expect(buttons).toHaveLength(2)
    fireEvent.click(buttons[1])
    expect(onSendQueuedNow).toHaveBeenCalledExactlyOnceWith(1)
    expect(onCancelQueued).not.toHaveBeenCalled()
  })

  it('offers no Send now with no turn to interrupt, or without the handler', () => {
    const { rerender } = render(<Composer
      status={{ state: 'idle', count: 2 }}
      onPrompt={() => {}} onInterrupt={() => {}} queued={queued} onSendQueuedNow={() => {}}
    />)
    expect(screen.queryByRole('button', sendNow)).toBeNull()
    rerender(<Composer
      status={{ state: 'working', count: 2 }}
      onPrompt={() => {}} onInterrupt={() => {}} queued={queued}
    />)
    expect(screen.queryByRole('button', sendNow)).toBeNull()
  })
})
