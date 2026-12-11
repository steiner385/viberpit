import { describe, it, expect, beforeEach } from 'vitest'
import { render, screen, act, fireEvent } from '@testing-library/react'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { NotificationsBell } from './NotificationsBell'
import { __resetNotifyStoreForTests, upsertEntry, isBellMounted } from '@/shell/notifyStore'

function Loc() {
  return <div data-testid="loc">{useLocation().search}</div>
}
const ui = (
  <MemoryRouter>
    <NotificationsBell />
    <Loc />
  </MemoryRouter>
)

describe('NotificationsBell', () => {
  beforeEach(() => __resetNotifyStoreForTests())

  it('shows the unseen count', () => {
    upsertEntry({ id: 'a', kind: 'info', title: 'A' })
    upsertEntry({ id: 'b', kind: 'success', title: 'B' })
    render(ui)
    expect(screen.getByRole('button', { name: 'Notifications (2)' })).toBeInTheDocument()
  })

  it('flags attention only when an unseen error exists', () => {
    upsertEntry({ id: 'a', kind: 'info', title: 'A' })
    render(ui)
    expect(screen.queryByRole('button', { name: /needs attention/ })).toBeNull()
    act(() => upsertEntry({ id: 'e', kind: 'error', title: 'E' }))
    expect(screen.getByRole('button', { name: 'Notifications (2, needs attention)' })).toBeInTheDocument()
  })

  it('registers as the mounted bell', () => {
    const { unmount } = render(ui)
    expect(isBellMounted()).toBe(true)
    unmount()
    expect(isBellMounted()).toBe(false)
  })

  it('click opens ?drawer=notifications', () => {
    render(ui)
    fireEvent.click(screen.getByRole('button', { name: 'Notifications' }))
    expect(screen.getByTestId('loc')).toHaveTextContent('drawer=notifications')
  })
})
