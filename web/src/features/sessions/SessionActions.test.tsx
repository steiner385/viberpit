import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { SessionActions } from './SessionActions'
import * as hooks from '@/api/hooks'

vi.mock('@/api/hooks', () => ({
  useCloseSession: vi.fn(),
  usePermanentDeleteSession: vi.fn(),
  // SessionActions itself no longer calls this — since Task 10 the rename flow
  // lives once, in SessionHeader, and this component only fires an `onRename`
  // callback. Kept in the factory because it replaces the whole module for
  // everything this file pulls in.
  useRenameSession: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  useSessionsViewing: vi.fn(),
  useAddCopilotAccount: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  useCopilotAddStatus: vi.fn(() => ({ data: undefined, isLoading: false })),
  useCancelCopilotAdd: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  useAssessDispatch: vi.fn(() => ({ assess: vi.fn() })),
}))

const nativeVoice = {
  available: false,
  followedId: null as string | null,
  voiceOn: false,
  start: vi.fn(async () => {}),
  stop: vi.fn(async () => {}),
  follow: vi.fn(async () => {}),
  unfollow: vi.fn(async () => {}),
}
vi.mock('@/native/useNativeVoice', () => ({ useNativeVoice: () => nativeVoice }))

// mutate(id, opts) helpers that synchronously invoke the success/error callbacks,
// so we can assert the archive-then-delete sequencing without async plumbing.
function successMutation() {
  return { mutate: vi.fn((_id: string, opts?: { onSuccess?: () => void }) => opts?.onSuccess?.()), isPending: false }
}
function errorMutation() {
  return { mutate: vi.fn((_id: string, opts?: { onError?: (e: unknown) => void }) => opts?.onError?.(new Error('boom'))), isPending: false }
}

beforeEach(() => {
  vi.clearAllMocks()
})

describe('SessionActions', () => {
  it('Archive: clicking archives the session then calls onDone (no dialog)', async () => {
    const user = userEvent.setup()
    const close = successMutation()
    const perm = successMutation()
    vi.mocked(hooks.useCloseSession).mockReturnValue(close as unknown as ReturnType<typeof hooks.useCloseSession>)
    vi.mocked(hooks.usePermanentDeleteSession).mockReturnValue(perm as unknown as ReturnType<typeof hooks.usePermanentDeleteSession>)
    const onDone = vi.fn()

    render(<SessionActions sessionId="s1" sessionName="My Session" onDone={onDone} />)

    await user.click(screen.getByRole('button', { name: /archive session my session/i }))

    expect(close.mutate).toHaveBeenCalledWith('s1')
    expect(onDone).toHaveBeenCalledTimes(1)
    expect(perm.mutate).not.toHaveBeenCalled()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('Delete: opens confirm, then archive-then-delete in order, then onDone', async () => {
    const user = userEvent.setup()
    const close = successMutation()
    const perm = successMutation()
    vi.mocked(hooks.useCloseSession).mockReturnValue(close as unknown as ReturnType<typeof hooks.useCloseSession>)
    vi.mocked(hooks.usePermanentDeleteSession).mockReturnValue(perm as unknown as ReturnType<typeof hooks.usePermanentDeleteSession>)
    const onDone = vi.fn()

    render(<SessionActions sessionId="s1" sessionName="My Session" onDone={onDone} />)

    await user.click(screen.getByRole('button', { name: /more session actions/i }))
    await user.click(screen.getByRole('menuitem', { name: /delete permanently/i }))

    // Confirm dialog appears; onDone not called yet.
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    expect(onDone).not.toHaveBeenCalled()

    await user.click(screen.getByRole('button', { name: /delete permanently/i }))

    expect(close.mutate).toHaveBeenCalledWith('s1', expect.anything())
    expect(perm.mutate).toHaveBeenCalledWith('s1', expect.anything())
    expect(close.mutate.mock.invocationCallOrder[0]).toBeLessThan(perm.mutate.mock.invocationCallOrder[0])
    expect(onDone).toHaveBeenCalledTimes(1)
  })

  it('Delete: if archive fails, it does NOT permanent-delete and does NOT call onDone', async () => {
    const user = userEvent.setup()
    const close = errorMutation()
    const perm = successMutation()
    vi.mocked(hooks.useCloseSession).mockReturnValue(close as unknown as ReturnType<typeof hooks.useCloseSession>)
    vi.mocked(hooks.usePermanentDeleteSession).mockReturnValue(perm as unknown as ReturnType<typeof hooks.usePermanentDeleteSession>)
    const onDone = vi.fn()

    render(<SessionActions sessionId="s1" sessionName="My Session" onDone={onDone} />)

    await user.click(screen.getByRole('button', { name: /more session actions/i }))
    await user.click(screen.getByRole('menuitem', { name: /delete permanently/i }))
    await user.click(screen.getByRole('button', { name: /delete permanently/i }))

    expect(perm.mutate).not.toHaveBeenCalled()
    expect(onDone).not.toHaveBeenCalled()
  })

  it('Delete: Cancel closes the dialog without mutating', async () => {
    const user = userEvent.setup()
    const close = successMutation()
    const perm = successMutation()
    vi.mocked(hooks.useCloseSession).mockReturnValue(close as unknown as ReturnType<typeof hooks.useCloseSession>)
    vi.mocked(hooks.usePermanentDeleteSession).mockReturnValue(perm as unknown as ReturnType<typeof hooks.usePermanentDeleteSession>)
    const onDone = vi.fn()

    render(<SessionActions sessionId="s1" sessionName="My Session" onDone={onDone} />)

    await user.click(screen.getByRole('button', { name: /more session actions/i }))
    await user.click(screen.getByRole('menuitem', { name: /delete permanently/i }))
    await user.click(screen.getByRole('button', { name: /cancel/i }))

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(close.mutate).not.toHaveBeenCalled()
    expect(perm.mutate).not.toHaveBeenCalled()
    expect(onDone).not.toHaveBeenCalled()
  })
})

describe('SessionActions — Rename delegates, it does not implement', () => {
  // Task 10 moved the rename flow (state + RenameDialog + useRenameSession) out
  // of here and into `SessionHeader`, which drives it from two triggers. These
  // two cases are what stops it growing back: a local dialog would show up as a
  // `role="dialog"` in the second one.
  // 2026-09-29 re-critique: on a 393px phone Back, ‹, ›, Archive and ⋯ each held
  // 44px and left the session title six characters. Archive is reversible and
  // folds into ⋯ below `narrow:`; the chevrons stay (the phone's only way
  // between sessions). Hidden, not unmounted — jsdom sees both homes.
  it('narrow: the Archive button folds into the ⋯ menu as an item that archives the same way', async () => {
    const user = userEvent.setup()
    const close = successMutation()
    vi.mocked(hooks.useCloseSession).mockReturnValue(close as unknown as ReturnType<typeof hooks.useCloseSession>)
    vi.mocked(hooks.usePermanentDeleteSession).mockReturnValue(successMutation() as unknown as ReturnType<typeof hooks.usePermanentDeleteSession>)
    const onDone = vi.fn()
    render(<SessionActions sessionId="s1" sessionName="My Session" onDone={onDone} />)

    expect(screen.getByRole('button', { name: /archive session my session/i })).toHaveClass('narrow:hidden')
    await user.click(screen.getByRole('button', { name: /more session actions/i }))
    const item = screen.getByTestId('session-actions-archive-item')
    expect(item).toHaveAttribute('role', 'menuitem')
    expect(item).toHaveClass('hidden', 'narrow:flex')
    await user.click(item)
    expect(close.mutate).toHaveBeenCalledWith('s1')
    expect(onDone).toHaveBeenCalledTimes(1)
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()
  })

  it('keyboard: focus moves into the menu, arrows rove and wrap, Escape returns to ⋯ (#1416, J7)', async () => {
    const user = userEvent.setup()
    vi.mocked(hooks.useCloseSession).mockReturnValue(successMutation() as unknown as ReturnType<typeof hooks.useCloseSession>)
    vi.mocked(hooks.usePermanentDeleteSession).mockReturnValue(successMutation() as unknown as ReturnType<typeof hooks.usePermanentDeleteSession>)

    render(<SessionActions sessionId="s1" sessionName="My Session" onDone={vi.fn()} onRename={vi.fn()} />)
    const trigger = screen.getByRole('button', { name: /more session actions/i })
    trigger.focus()
    await user.keyboard('{Enter}')
    const rename = screen.getByRole('menuitem', { name: /rename/i })
    expect(rename).toHaveFocus()
    await user.keyboard('{End}')
    expect(screen.getByRole('menuitem', { name: /delete permanently/i })).toHaveFocus()
    await user.keyboard('{ArrowDown}')
    expect(rename).toHaveFocus()
    await user.keyboard('{ArrowUp}')
    expect(screen.getByRole('menuitem', { name: /delete permanently/i })).toHaveFocus()
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()
    expect(trigger).toHaveFocus()
  })

  it('shows no Rename item when no onRename is given', async () => {
    const user = userEvent.setup()
    vi.mocked(hooks.useCloseSession).mockReturnValue(successMutation() as unknown as ReturnType<typeof hooks.useCloseSession>)
    vi.mocked(hooks.usePermanentDeleteSession).mockReturnValue(successMutation() as unknown as ReturnType<typeof hooks.usePermanentDeleteSession>)

    render(<SessionActions sessionId="s1" sessionName="My Session" onDone={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: /more session actions/i }))
    expect(screen.queryByRole('menuitem', { name: /rename/i })).not.toBeInTheDocument()
    // The lower bound: the menu really opened, so the absence means something.
    expect(screen.getByRole('menuitem', { name: /delete permanently/i })).toBeInTheDocument()
  })

  it('calls onRename, closes the menu, and opens no dialog of its own', async () => {
    const user = userEvent.setup()
    vi.mocked(hooks.useCloseSession).mockReturnValue(successMutation() as unknown as ReturnType<typeof hooks.useCloseSession>)
    vi.mocked(hooks.usePermanentDeleteSession).mockReturnValue(successMutation() as unknown as ReturnType<typeof hooks.usePermanentDeleteSession>)
    const onRename = vi.fn()

    render(<SessionActions sessionId="s1" sessionName="My Session" onDone={vi.fn()} onRename={onRename} />)
    await user.click(screen.getByRole('button', { name: /more session actions/i }))
    await user.click(screen.getByRole('menuitem', { name: /rename/i }))

    expect(onRename).toHaveBeenCalledOnce()
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })
})

describe('SessionActions — Reload session', () => {
  it('renders a "Reload session" item only when onReload is given, and calls it', async () => {
    const user = userEvent.setup()
    vi.mocked(hooks.useCloseSession).mockReturnValue(successMutation() as unknown as ReturnType<typeof hooks.useCloseSession>)
    vi.mocked(hooks.usePermanentDeleteSession).mockReturnValue(successMutation() as unknown as ReturnType<typeof hooks.usePermanentDeleteSession>)
    const onReload = vi.fn()

    const { rerender } = render(
      <SessionActions sessionId="s1" sessionName="My Session" onDone={vi.fn()} />,
    )
    await user.click(screen.getByRole('button', { name: /more session actions/i }))
    expect(screen.queryByRole('menuitem', { name: /reload session/i })).not.toBeInTheDocument()

    rerender(
      <SessionActions sessionId="s1" sessionName="My Session" onDone={vi.fn()} onReload={onReload} />,
    )
    const item = screen.getByRole('menuitem', { name: /reload session/i })
    await user.click(item)

    expect(onReload).toHaveBeenCalledTimes(1)
    // The menu closes on selection, like Rename.
    await waitFor(() => expect(screen.queryByRole('menu')).not.toBeInTheDocument())
  })
})

describe('SessionActions — Next best account', () => {
  it('renders the item only when onRotate is given, and calls it', async () => {
    const user = userEvent.setup()
    vi.mocked(hooks.useCloseSession).mockReturnValue(successMutation() as unknown as ReturnType<typeof hooks.useCloseSession>)
    vi.mocked(hooks.usePermanentDeleteSession).mockReturnValue(successMutation() as unknown as ReturnType<typeof hooks.usePermanentDeleteSession>)
    const onRotate = vi.fn()

    const { rerender } = render(<SessionActions sessionId="s1" sessionName="My Session" onDone={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: /more session actions/i }))
    expect(screen.queryByRole('menuitem', { name: /next best account/i })).not.toBeInTheDocument()

    rerender(<SessionActions sessionId="s1" sessionName="My Session" onDone={vi.fn()} onRotate={onRotate} />)
    await user.click(screen.getByRole('menuitem', { name: /next best account/i }))
    expect(onRotate).toHaveBeenCalledTimes(1)
    await waitFor(() => expect(screen.queryByRole('menu')).not.toBeInTheDocument())
  })
})

describe('SessionActions — Move to host (D-17)', () => {
  it('renders the item only when onMoveHost is given, and calls it', async () => {
    const user = userEvent.setup()
    vi.mocked(hooks.useCloseSession).mockReturnValue(successMutation() as unknown as ReturnType<typeof hooks.useCloseSession>)
    vi.mocked(hooks.usePermanentDeleteSession).mockReturnValue(successMutation() as unknown as ReturnType<typeof hooks.usePermanentDeleteSession>)
    const onMoveHost = vi.fn()

    const { rerender } = render(<SessionActions sessionId="s1" sessionName="My Session" onDone={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: /more session actions/i }))
    expect(screen.queryByRole('menuitem', { name: /move to host/i })).not.toBeInTheDocument()

    rerender(<SessionActions sessionId="s1" sessionName="My Session" onDone={vi.fn()} onMoveHost={onMoveHost} />)
    await user.click(screen.getByRole('menuitem', { name: 'Move to host…' }))
    expect(onMoveHost).toHaveBeenCalledTimes(1)
    await waitFor(() => expect(screen.queryByRole('menu')).not.toBeInTheDocument())
  })
})

describe('SessionActions — Follow on this phone (Android app)', () => {
  beforeEach(() => {
    ;(window as { ViberPitAndroid?: unknown }).ViberPitAndroid = { postMessage() {} }
    vi.mocked(hooks.useCloseSession).mockReturnValue(successMutation() as unknown as ReturnType<typeof hooks.useCloseSession>)
    vi.mocked(hooks.usePermanentDeleteSession).mockReturnValue(successMutation() as unknown as ReturnType<typeof hooks.usePermanentDeleteSession>)
    Object.assign(nativeVoice, { available: true, followedId: null })
  })
  afterEach(() => { delete (window as { ViberPitAndroid?: unknown }).ViberPitAndroid })

  it('follows the session with its name, and closes the menu', async () => {
    const user = userEvent.setup()
    render(<SessionActions sessionId="s1" sessionName="My Session" onDone={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: /more session actions/i }))
    await user.click(await screen.findByRole('menuitem', { name: 'Follow on this phone' }))
    expect(nativeVoice.follow).toHaveBeenCalledWith('s1', 'My Session')
    await waitFor(() => expect(screen.queryByRole('menu')).not.toBeInTheDocument())
  })

  it('offers "Stop following" for the followed session', async () => {
    const user = userEvent.setup()
    nativeVoice.followedId = 's1'
    render(<SessionActions sessionId="s1" sessionName="My Session" onDone={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: /more session actions/i }))
    await user.click(await screen.findByRole('menuitem', { name: 'Stop following' }))
    expect(nativeVoice.unfollow).toHaveBeenCalledTimes(1)
    expect(nativeVoice.follow).not.toHaveBeenCalled()
  })

  it('shows no item when voice is unavailable', async () => {
    const user = userEvent.setup()
    nativeVoice.available = false
    render(<SessionActions sessionId="s1" sessionName="My Session" onDone={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: /more session actions/i }))
    await screen.findByRole('menuitem', { name: /delete permanently/i })
    await act(async () => {})
    expect(screen.queryByRole('menuitem', { name: /follow/i })).not.toBeInTheDocument()
  })

  it('shows no item outside the app', async () => {
    const user = userEvent.setup()
    delete (window as { ViberPitAndroid?: unknown }).ViberPitAndroid
    render(<SessionActions sessionId="s1" sessionName="My Session" onDone={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: /more session actions/i }))
    await act(async () => {})
    expect(screen.queryByRole('menuitem', { name: /follow/i })).not.toBeInTheDocument()
  })
})
