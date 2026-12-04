import { describe, it, expect, beforeEach, vi } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { PermissionCard } from './PermissionCard'
import type { Block } from '@/session/reducer'

type PermBlock = Extract<Block, { kind: 'permission' }>

const bashPerm: PermBlock = {
  kind: 'permission',
  id: 'perm-1',
  permId: 'perm-1',
  tool: 'Bash',
  toolKind: 'bash',
  input: { command: 'npm test' },
  plan: false,
}

const planPerm: PermBlock = {
  ...bashPerm,
  id: 'perm-2',
  permId: 'perm-2',
  plan: true,
}

const destructiveAppActionPerm: PermBlock = {
  ...bashPerm,
  id: 'perm-3',
  permId: 'perm-3',
  tool: 'mcp__viberpit__delete_session',
  toolKind: 'app_action',
  input: {},
  alwaysAllowed: false,
}

const sugPerm: PermBlock = {
  ...bashPerm,
  ruleSuggestions: [{ pattern: 'Bash(npm test)', description: 'Run npm test', level: 'ok' }],
}

const ruleProps = () => ({
  hasRepo: true,
  onPreviewRule: vi.fn().mockResolvedValue({
    valid: true, level: 'ok', reasons: [], description: 'd', needsConfirmation: false, coversRequest: true, alsoPending: 0,
  }),
  onGrantRule: vi.fn().mockResolvedValue({}),
})

// The assistant drawer's variant (#3527): a mutating app tool the server marked grantable.
const assistantPerm: PermBlock = {
  ...bashPerm,
  tool: 'mcp__viberpit__close_issue',
  toolKind: 'app_action',
  input: { refs: ['o/r#1'] },
  ruleSuggestions: [{ pattern: 'mcp__viberpit__close_issue', description: 'The MCP tool', level: 'ok' }],
}

describe('PermissionCard — assistant drawer (#3527)', () => {
  const assistantProps = () => ({ ...ruleProps(), hasRepo: false, assistant: true })

  it('offers Allow for this conversation and Always allow… next to Allow / Deny', () => {
    render(<PermissionCard block={assistantPerm} onDecision={vi.fn()} {...assistantProps()} />)
    const group = screen.getByRole('group', { name: /Permission request/ })
    const names = within(group).getAllByRole('button').map((b) => b.textContent)
    expect(names).toEqual(['Allow once', 'Allow for this conversation', 'Always allow…', 'Deny'])
  })

  it('the chooser offers the two lifetimes, this conversation only by default, and no repo', async () => {
    const user = userEvent.setup()
    const props = assistantProps()
    render(<PermissionCard block={assistantPerm} onDecision={vi.fn()} {...props} />)
    await user.click(screen.getByRole('button', { name: /^Always allow/ }))
    const radios = within(screen.getByRole('group', { name: 'Applies to' })).getAllByRole('radio')
    expect(radios.map((r) => r.closest('label')?.textContent)).toEqual(['This conversation only', 'Always'])
    expect(screen.getByRole('radio', { name: /This conversation only/ })).toBeChecked()
    await user.click(screen.getByRole('radio', { name: /^Always/ }))
    await vi.waitFor(() => expect(screen.getByRole('button', { name: 'Grant' })).toBeEnabled())
    await user.click(screen.getByRole('button', { name: 'Grant' }))
    expect(props.onGrantRule).toHaveBeenCalledWith('perm-1', 'mcp__viberpit__close_issue', 'global', false)
  })

  it('a never-list tool shows only Allow once and Deny', () => {
    render(<PermissionCard block={destructiveAppActionPerm} onDecision={vi.fn()} {...assistantProps()} />)
    const group = screen.getByRole('group', { name: /Permission request/ })
    expect(within(group).getAllByRole('button').map((b) => b.textContent)).toEqual(['Allow once', 'Deny'])
  })
})

describe('PermissionCard — Always allow… chooser', () => {
  it('shows four buttons in order: Allow once, Allow for this session, Always allow…, Deny', () => {
    render(<PermissionCard block={sugPerm} onDecision={vi.fn()} {...ruleProps()} />)
    const group = screen.getByRole('group', { name: /Permission request/ })
    const names = within(group).getAllByRole('button').map((b) => b.textContent)
    expect(names).toEqual(['Allow once', 'Allow for this session', 'Always allow…', 'Deny'])
  })

  it('Allow for this session sends the always decision with no chooser', async () => {
    const user = userEvent.setup()
    const onDecision = vi.fn()
    render(<PermissionCard block={sugPerm} onDecision={onDecision} {...ruleProps()} />)
    await user.click(screen.getByRole('button', { name: /^Allow for this session/ }))
    expect(onDecision).toHaveBeenCalledWith('perm-1', 'always')
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('chooser opens on This repo when the session has a repo', async () => {
    const user = userEvent.setup()
    render(<PermissionCard block={sugPerm} onDecision={vi.fn()} {...ruleProps()} hasRepo />)
    await user.click(screen.getByRole('button', { name: /^Always allow… — Bash/ }))
    expect(screen.getByRole('radio', { name: /This repo/ })).toBeChecked()
  })

  it('chooser opens on This session when there is no repo', async () => {
    const user = userEvent.setup()
    render(<PermissionCard block={sugPerm} onDecision={vi.fn()} {...ruleProps()} hasRepo={false} />)
    await user.click(screen.getByRole('button', { name: /^Always allow… — Bash/ }))
    expect(screen.getByRole('radio', { name: /This session/ })).toBeChecked()
  })

  it('digits 1-4 follow the visual order', async () => {
    const user = userEvent.setup()
    const onDecision = vi.fn()
    render(<PermissionCard block={sugPerm} onDecision={onDecision} {...ruleProps()} />)
    await user.keyboard('1')
    expect(onDecision).toHaveBeenLastCalledWith('perm-1', 'allow')
    await user.keyboard('2')
    expect(onDecision).toHaveBeenLastCalledWith('perm-1', 'always')
    await user.keyboard('4')
    expect(onDecision).toHaveBeenLastCalledWith('perm-1', 'deny')
    expect(onDecision).toHaveBeenCalledTimes(3)
    await user.keyboard('3')
    expect(screen.getByRole('dialog', { name: 'Always allow' })).toBeInTheDocument()
  })

  it('shows it in interactive mode when suggestions exist', () => {
    render(<PermissionCard block={sugPerm} onDecision={vi.fn()} {...ruleProps()} />)
    expect(screen.getByRole('button', { name: /^Always allow… — Bash/ })).toBeInTheDocument()
  })

  it('opens the dialog instead of deciding, and digit 3 / A open it too', async () => {
    const user = userEvent.setup()
    const onDecision = vi.fn()
    render(<PermissionCard block={sugPerm} onDecision={onDecision} {...ruleProps()} />)
    await user.click(screen.getByRole('button', { name: /^Always allow… — Bash/ }))
    expect(screen.getByRole('dialog', { name: 'Always allow' })).toBeInTheDocument()
    expect(onDecision).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByRole('dialog')).toBeNull()
    await user.keyboard('3')
    expect(screen.getByRole('dialog', { name: 'Always allow' })).toBeInTheDocument()
  })

  it('A opens the chooser when focus is in the card', async () => {
    const user = userEvent.setup()
    render(<PermissionCard block={sugPerm} onDecision={vi.fn()} {...ruleProps()} />)
    await user.keyboard('a')
    expect(screen.getByRole('dialog', { name: 'Always allow' })).toBeInTheDocument()
  })

  it('without rule props, shows three buttons (no Always allow…)', () => {
    render(<PermissionCard block={sugPerm} onDecision={vi.fn()} />)
    const group = screen.getByRole('group', { name: /Permission request/ })
    expect(within(group).getAllByRole('button').map((b) => b.textContent))
      .toEqual(['Allow once', 'Allow for this session', 'Deny'])
  })

  it('engine-managed card (no suggestions) shows three buttons and the session grant decides directly', async () => {
    const user = userEvent.setup()
    const onDecision = vi.fn()
    render(<PermissionCard block={bashPerm} onDecision={onDecision} {...ruleProps()} />)
    expect(screen.queryByRole('button', { name: /^Always allow/ })).toBeNull()
    await user.click(screen.getByRole('button', { name: /^Allow for this session/ }))
    expect(onDecision).toHaveBeenCalledWith('perm-1', 'always')
    expect(screen.queryByRole('dialog')).toBeNull()
  })
})

describe('PermissionCard', () => {
  beforeEach(() => { vi.clearAllMocks() })

  it('renders Allow once, Deny and Allow for this session without rule wiring', () => {
    render(<PermissionCard block={bashPerm} onDecision={vi.fn()} />)
    // Use exact aria-label patterns; "Allow" button must not match "Always allow"
    expect(screen.getByRole('button', { name: /^Allow once — Bash/i })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /^Deny — Bash/i })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /^Allow for this session/i })).toBeInTheDocument()
  })

  it('hides Allow for this session when the server would degrade it to allow-once', () => {
    render(<PermissionCard block={{ ...bashPerm, sessionGrantEffective: false }} onDecision={vi.fn()} />)
    expect(screen.queryByRole('button', { name: /^Allow for this session/i })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: /^Allow once — Bash/i })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /^Deny — Bash/i })).toBeInTheDocument()
  })

  it('keeps Allow for this session when the server says it takes effect', () => {
    render(<PermissionCard block={{ ...bashPerm, sessionGrantEffective: true }} onDecision={vi.fn()} />)
    expect(screen.getByRole('button', { name: /^Allow for this session/i })).toBeInTheDocument()
  })

  it('shows Allow for this session in auto mode', () => {
    render(<PermissionCard block={bashPerm} onDecision={vi.fn()} />)
    expect(screen.getByRole('button', { name: /^Allow for this session/i })).toBeInTheDocument()
  })

  it('shows Allow for this session when mode is undefined (default)', () => {
    render(<PermissionCard block={bashPerm} onDecision={vi.fn()} />)
    expect(screen.getByRole('button', { name: /^Allow for this session/i })).toBeInTheDocument()
  })

  it('renders plan variant buttons when block.plan is true', () => {
    render(<PermissionCard block={planPerm} onDecision={vi.fn()} />)
    expect(screen.getByRole('button', { name: /approve.*run/i })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /keep planning/i })).toBeInTheDocument()
  })

  it('calls onDecision with allow on Allow once click', async () => {
    const user = userEvent.setup()
    const onDecision = vi.fn()
    render(<PermissionCard block={bashPerm} onDecision={onDecision} />)
    await user.click(screen.getByRole('button', { name: /^Allow once — Bash/i }))
    expect(onDecision).toHaveBeenCalledWith('perm-1', 'allow')
  })

  it('calls onDecision with deny on Deny click', async () => {
    const user = userEvent.setup()
    const onDecision = vi.fn()
    render(<PermissionCard block={bashPerm} onDecision={onDecision} />)
    await user.click(screen.getByRole('button', { name: /^Deny — Bash/i }))
    expect(onDecision).toHaveBeenCalledWith('perm-1', 'deny')
  })

  it('calls onDecision with always on Allow for this session click', async () => {
    const user = userEvent.setup()
    const onDecision = vi.fn()
    render(<PermissionCard block={bashPerm} onDecision={onDecision} />)
    await user.click(screen.getByRole('button', { name: /^Allow for this session/i }))
    expect(onDecision).toHaveBeenCalledWith('perm-1', 'always')
  })

  it('moves focus to primary button on mount', () => {
    render(<PermissionCard block={bashPerm} onDecision={vi.fn()} />)
    const primary = screen.getByRole('button', { name: /^Allow once — Bash/i })
    expect(document.activeElement).toBe(primary)
  })

  it('digit 1 allows, 2 allows for the session, 3 denies (no chooser)', async () => {
    const user = userEvent.setup()
    const onDecision = vi.fn()
    render(<PermissionCard block={bashPerm} onDecision={onDecision} />)
    await user.keyboard('1')
    expect(onDecision).toHaveBeenCalledWith('perm-1', 'allow')
    await user.keyboard('2')
    expect(onDecision).toHaveBeenCalledWith('perm-1', 'always')
    await user.keyboard('3')
    expect(onDecision).toHaveBeenCalledWith('perm-1', 'deny')
  })

  it('ArrowDown then Enter allows for the session', async () => {
    const user = userEvent.setup()
    const onDecision = vi.fn()
    render(<PermissionCard block={bashPerm} onDecision={onDecision} />)
    await user.keyboard('{ArrowDown}{Enter}')
    expect(onDecision).toHaveBeenCalledWith('perm-1', 'always')
  })

  it('hides Allow for this session for a destructive app_action even in auto mode', () => {
    render(<PermissionCard block={destructiveAppActionPerm} onDecision={vi.fn()} />)
    const group = screen.getByRole('group', { name: /Permission request/ })
    expect(within(group).getAllByRole('button').map((b) => b.textContent)).toEqual(['Allow once', 'Deny'])
  })

  it('digit 3 is ignored for a destructive app_action (no session-grant button)', async () => {
    const user = userEvent.setup()
    const onDecision = vi.fn()
    render(<PermissionCard block={destructiveAppActionPerm} onDecision={onDecision} />)
    await user.keyboard('3')
    expect(onDecision).not.toHaveBeenCalled()
  })

  it('plan variant: digit 1 approves, 2 opens the comment field without answering', async () => {
    const user = userEvent.setup()
    const onDecision = vi.fn()
    render(<PermissionCard block={planPerm} onDecision={onDecision} />)
    await user.keyboard('2')
    expect(onDecision).not.toHaveBeenCalled()
    expect(screen.getByRole('textbox', { name: /what should change/i })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /^Approve & run/i }))
    expect(onDecision).toHaveBeenCalledWith(planPerm.permId, 'allow')
  })

  it('plan variant: digit 1 approves', async () => {
    const user = userEvent.setup()
    const onDecision = vi.fn()
    render(<PermissionCard block={planPerm} onDecision={onDecision} />)
    await user.keyboard('1')
    expect(onDecision).toHaveBeenCalledWith(planPerm.permId, 'allow')
  })

  it('lists batch items on the card', () => {
    const batchPerm: PermBlock = {
      ...bashPerm,
      id: 'perm-4',
      permId: 'perm-4',
      tool: 'mcp__viberpit__archive_sessions',
      toolKind: 'app_action',
      input: {},
      items: ['Fix auth', 'CSV importer'],
    }
    render(<PermissionCard block={batchPerm} onDecision={vi.fn()} />)
    expect(screen.getByText('Fix auth')).toBeInTheDocument()
    expect(screen.getByText('CSV importer')).toBeInTheDocument()
  })

  it('renders no item list when items is absent', () => {
    render(<PermissionCard block={bashPerm} onDecision={vi.fn()} />)
    expect(screen.queryByRole('list')).toBeNull()
  })
})

// 2026-09-29 Sessions critique, P0: the command the operator is approving was a
// one-line `text-xs truncate` of a 60-char summary, and "Yes, always" — the
// broadest grant — wore the heaviest button. The card is the highest-stakes tap
// on the surface; it must show the whole request and weight the safe answer.
describe('PermissionCard — readable request, honest weighting', () => {
  const LONG_CMD = 'cd /srv/repo && git fetch origin && git rebase origin/master && npm ci && npm run build && npm run test -- --reporter=dot && git push --force-with-lease origin feat/x'

  it('shows the FULL command, not the 60-character summary', () => {
    render(<PermissionCard block={{ ...bashPerm, input: { command: LONG_CMD } }} onDecision={vi.fn()} />)
    expect(screen.getByTestId('permission-detail')).toHaveTextContent(LONG_CMD)
  })

  it('keeps the request block scrollable rather than clipped to one line', () => {
    render(<PermissionCard block={{ ...bashPerm, input: { command: LONG_CMD } }} onDecision={vi.fn()} />)
    const detail = screen.getByTestId('permission-detail')
    expect(detail).not.toHaveClass('truncate')
    expect(detail).toHaveClass('overflow-y-auto')
    // Keyboard users can scroll it.
    expect(detail).toHaveAttribute('tabindex', '0')
  })

  it('names the actions on the buttons, never Yes / No', () => {
    render(<PermissionCard block={bashPerm} onDecision={vi.fn()} />)
    expect(screen.getByRole('button', { name: /^Allow once — Bash/ })).toHaveTextContent(/^Allow once$/)
    expect(screen.getByRole('button', { name: /^Deny — Bash/ })).toHaveTextContent(/^Deny$/)
    expect(screen.getByRole('button', { name: /^Allow for this session/ })).toHaveTextContent(/^Allow for this session$/)
    expect(screen.queryByText(/^Yes/)).toBeNull()
  })

  it('weights Allow as the primary action and Always allow… as a quiet tertiary one', () => {
    render(<PermissionCard block={sugPerm} onDecision={vi.fn()} {...ruleProps()} />)
    const allow = screen.getByRole('button', { name: /^Allow once — Bash/ })
    const always = screen.getByRole('button', { name: /^Always allow… — Bash/ })
    expect(document.activeElement).toBe(allow)
    // The filled tokens belong to Allow (success) and to the plan card's accent
    // primary — never to the standing grant.
    expect(always).not.toHaveClass('bg-accent')
    expect(always).not.toHaveClass('bg-success-strong')
    expect(always.className).toMatch(/text-ink-muted/)
  })

  it('shows every changed path for a multi-file edit', () => {
    render(
      <PermissionCard
        block={{ ...bashPerm, tool: 'Edit', toolKind: 'edit', input: { changes: [{ path: 'web/src/a.tsx' }, { path: 'web/src/b.tsx' }, { path: 'server/c.py' }] } }}
        onDecision={vi.fn()}
      />,
    )
    const detail = screen.getByTestId('permission-detail')
    expect(detail).toHaveTextContent('web/src/a.tsx')
    expect(detail).toHaveTextContent('web/src/b.tsx')
    expect(detail).toHaveTextContent('server/c.py')
  })

  it('shows the raw input for a tool shape it does not summarise, so nothing is approved blind', () => {
    render(
      <PermissionCard
        block={{ ...bashPerm, tool: 'mcp__viberpit__archive_sessions', toolKind: 'app_action', input: { sessionIds: ['abc-123'], reason: 'stale' } }}
        onDecision={vi.fn()}
      />,
    )
    expect(screen.getByTestId('permission-detail')).toHaveTextContent('abc-123')
  })

  it('renders no detail block when there is nothing beyond the tool name', () => {
    render(<PermissionCard block={{ ...bashPerm, tool: 'WebSearch', toolKind: 'web', input: {} }} onDecision={vi.fn()} />)
    expect(screen.queryByTestId('permission-detail')).toBeNull()
  })

  it('lets long batch items wrap instead of clipping them', () => {
    render(
      <PermissionCard
        block={{ ...bashPerm, tool: 'mcp__viberpit__archive_sessions', toolKind: 'app_action', input: {}, items: ['A very long session title that would otherwise be clipped to one line with an ellipsis on a phone'] }}
        onDecision={vi.fn()}
      />,
    )
    expect(screen.getByRole('listitem')).not.toHaveClass('truncate')
  })
})

describe('PermissionCard — plan comments (Keep planning)', () => {
  const field = () => screen.getByRole('textbox', { name: /what should change/i })

  it('Keep planning opens an optional comment field and answers nothing yet', async () => {
    const user = userEvent.setup()
    const onDecision = vi.fn()
    render(<PermissionCard block={planPerm} onDecision={onDecision} />)
    expect(screen.queryByRole('textbox', { name: /what should change/i })).toBeNull()
    await user.click(screen.getByRole('button', { name: /^Keep planning/i }))
    expect(field()).toHaveFocus()
    expect(onDecision).not.toHaveBeenCalled()
  })

  it('Send & keep planning denies with the comment as the message', async () => {
    const user = userEvent.setup()
    const onDecision = vi.fn()
    render(<PermissionCard block={planPerm} onDecision={onDecision} />)
    await user.click(screen.getByRole('button', { name: /^Keep planning/i }))
    await user.type(field(), 'split step 3')
    await user.click(screen.getByRole('button', { name: /^Send & keep planning/i }))
    expect(onDecision).toHaveBeenCalledTimes(1)
    expect(onDecision).toHaveBeenCalledWith(planPerm.permId, 'deny', 'split step 3')
  })

  it('a blank or whitespace comment denies with no message — exactly as Keep planning did before', async () => {
    const user = userEvent.setup()
    const onDecision = vi.fn()
    render(<PermissionCard block={planPerm} onDecision={onDecision} />)
    await user.click(screen.getByRole('button', { name: /^Keep planning/i }))
    await user.type(field(), '   ')
    await user.click(screen.getByRole('button', { name: /^Send & keep planning/i }))
    expect(onDecision).toHaveBeenCalledTimes(1)
    expect(onDecision.mock.calls[0]).toEqual([planPerm.permId, 'deny'])
  })

  it('Cancel closes the field without answering', async () => {
    const user = userEvent.setup()
    const onDecision = vi.fn()
    render(<PermissionCard block={planPerm} onDecision={onDecision} />)
    await user.click(screen.getByRole('button', { name: /^Keep planning/i }))
    await user.type(field(), 'never mind')
    await user.click(screen.getByRole('button', { name: /^Cancel/i }))
    expect(screen.queryByRole('textbox', { name: /what should change/i })).toBeNull()
    expect(onDecision).not.toHaveBeenCalled()
  })

  it('Esc in the field cancels without answering', async () => {
    const user = userEvent.setup()
    const onDecision = vi.fn()
    render(<PermissionCard block={planPerm} onDecision={onDecision} />)
    await user.click(screen.getByRole('button', { name: /^Keep planning/i }))
    await user.type(field(), 'hmm')
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('textbox', { name: /what should change/i })).toBeNull()
    expect(onDecision).not.toHaveBeenCalled()
  })

  it.each([
    ['Cancel', async (user: ReturnType<typeof userEvent.setup>) => {
      await user.click(screen.getByRole('button', { name: /^Cancel/i }))
    }],
    ['Esc in the field', async (user: ReturnType<typeof userEvent.setup>) => {
      await user.keyboard('{Escape}')
    }],
  ])('focus returns to Keep planning after %s', async (_label, close) => {
    const user = userEvent.setup()
    render(<PermissionCard block={planPerm} onDecision={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: /^Keep planning/i }))
    expect(field()).toHaveFocus()
    await close(user)
    expect(screen.queryByRole('textbox', { name: /what should change/i })).toBeNull()
    expect(screen.getByRole('button', { name: /^Keep planning/i })).toHaveFocus()
  })

  it('typing digits in the field never triggers the card digit shortcuts', async () => {
    const user = userEvent.setup()
    const onDecision = vi.fn()
    render(<PermissionCard block={planPerm} onDecision={onDecision} />)
    await user.click(screen.getByRole('button', { name: /^Keep planning/i }))
    await user.type(field(), '1 2')
    expect(field()).toHaveValue('1 2')
    expect(onDecision).not.toHaveBeenCalled()
  })
})
