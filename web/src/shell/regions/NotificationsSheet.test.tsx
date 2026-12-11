import { describe, it, expect, beforeEach, vi } from 'vitest'
import { render, screen, act, fireEvent, within } from '@testing-library/react'
import { NotificationsSheet } from './NotificationsSheet'
import {
  __resetNotifyStoreForTests, upsertEntry, useUnseenSummary, NOTIFY_STORAGE_KEY,
} from '@/shell/notifyStore'

function Count() {
  return <span data-testid="unseen">{useUnseenSummary().count}</span>
}

describe('NotificationsSheet', () => {
  beforeEach(() => {
    localStorage.clear()
    __resetNotifyStoreForTests()
  })

  it('shows an empty state', () => {
    render(<NotificationsSheet />)
    expect(screen.getByText('No notifications yet')).toBeInTheDocument()
  })

  it('marks all seen on mount and when new entries arrive while open', () => {
    upsertEntry({ id: 'a', kind: 'info', title: 'A' })
    render(<><Count /><NotificationsSheet /></>)
    expect(screen.getByTestId('unseen')).toHaveTextContent('0')
    act(() => upsertEntry({ id: 'b', kind: 'info', title: 'B' }))
    expect(screen.getByTestId('unseen')).toHaveTextContent('0')
  })

  it('lists newest first with title, description or historyText, and relative time', () => {
    upsertEntry({ id: 'old', kind: 'success', title: 'Old one', historyText: 'persisted text', at: Date.now() - 3 * 3600_000 })
    upsertEntry({ id: 'new', kind: 'error', title: 'New one', description: <b>live body</b>, at: Date.now() - 5000 })
    render(<NotificationsSheet />)
    const items = screen.getAllByRole('listitem')
    expect(items).toHaveLength(2)
    expect(within(items[0]).getByText('New one')).toBeInTheDocument()
    expect(within(items[0]).getByText('live body')).toBeInTheDocument()
    expect(within(items[0]).getByText('5s ago')).toBeInTheDocument()
    expect(within(items[1]).getByText('persisted text')).toBeInTheDocument()
    expect(within(items[1]).getByText('3h ago')).toBeInTheDocument()
  })

  it('action button runs once then reads Done', async () => {
    const onClick = vi.fn()
    upsertEntry({ id: 'a', kind: 'info', title: 'A', action: { label: 'Retry', onClick } })
    render(<NotificationsSheet />)
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Retry' })) })
    expect(onClick).toHaveBeenCalledTimes(1)
    const done = screen.getByRole('button', { name: 'Done' })
    expect(done).toBeDisabled()
  })

  it('hydrated entry shows actionLabel text but no button', () => {
    localStorage.setItem(NOTIFY_STORAGE_KEY, JSON.stringify([
      { id: 'h', kind: 'info', title: 'Hydrated', actionLabel: 'Undo', at: Date.now(), seen: true },
    ]))
    __resetNotifyStoreForTests({ rehydrate: true })
    render(<NotificationsSheet />)
    expect(screen.getByText('Undo')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Undo' })).toBeNull()
  })

  it('Clear all empties the list', () => {
    upsertEntry({ id: 'a', kind: 'info', title: 'A' })
    render(<NotificationsSheet />)
    fireEvent.click(screen.getByRole('button', { name: 'Clear all' }))
    expect(screen.getByText('No notifications yet')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Clear all' })).toBeNull()
  })
})
