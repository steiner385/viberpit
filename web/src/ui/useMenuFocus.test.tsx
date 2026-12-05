import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { ExportMenu } from '@/features/sessions/ExportMenu'
import { SessionActions } from '@/features/sessions/SessionActions'
import { CardMenu } from '@/ui/list/CardMenu'

vi.mock('@/api/transcript', () => ({ downloadTranscript: vi.fn() }))
vi.mock('@/api/hooks', () => ({
  useCloseSession: () => ({ mutate: vi.fn(), isPending: false }),
  usePermanentDeleteSession: () => ({ mutate: vi.fn(), isPending: false }),
}))
vi.mock('@/native/LazyVoiceControls', () => ({ LazyFollowSessionItem: () => null }))

// One contract, every hand-built menu (#3670): focus lands on the first item,
// arrows wrap, Home/End jump, Escape closes and returns focus to the trigger.
const MENUS: [string, () => React.ReactElement, string][] = [
  ['ExportMenu', () => <ExportMenu sessionId="s" />, 'Export transcript'],
  ['SessionActions', () => <SessionActions sessionId="s" sessionName="S" onDone={() => {}} onReload={() => {}} />, 'More session actions'],
  ['CardMenu', () => (
    <CardMenu label="More actions for S">
      {() => (
        <>
          <button type="button" role="menuitem">One</button>
          <button type="button" role="menuitem">Two</button>
          <button type="button" role="menuitem">Three</button>
        </>
      )}
    </CardMenu>
  ), 'More actions for S'],
]

describe.each(MENUS)('%s menu focus', (_name, ui, triggerName) => {
  it('focuses the first item, arrows/Home/End move, Escape returns to the trigger', async () => {
    const user = userEvent.setup()
    render(ui())
    const trigger = screen.getByRole('button', { name: triggerName })
    await user.click(trigger)
    const items = screen.getAllByRole('menuitem').filter((el) => getComputedStyle(el).display !== 'none')
    expect(items[0]).toHaveFocus()
    await user.keyboard('{ArrowDown}')
    expect(items[1]).toHaveFocus()
    await user.keyboard('{End}')
    expect(items[items.length - 1]).toHaveFocus()
    await user.keyboard('{ArrowDown}')
    expect(items[0]).toHaveFocus()
    await user.keyboard('{ArrowUp}')
    expect(items[items.length - 1]).toHaveFocus()
    await user.keyboard('{Home}')
    expect(items[0]).toHaveFocus()
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('menu')).toBeNull()
    expect(trigger).toHaveFocus()
  })
})
