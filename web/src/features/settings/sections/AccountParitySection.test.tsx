import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ParityMatrix } from '@/api/types'

vi.mock('@/api/hooks', () => ({
  useAccountParity: vi.fn(),
  useRefreshAccountParity: vi.fn(),
  useLiftConnector: vi.fn(),
}))
vi.mock('./McpAuthFlow', () => ({
  McpAuthFlow: ({ server }: { server: string }) => <div>auth-flow:{server}</div>,
}))

import AccountParitySection from './AccountParitySection'
import { useAccountParity, useLiftConnector, useRefreshAccountParity } from '@/api/hooks'
import { queryResult, mutationResult } from '@/test/reactQuery'

const MATRIX: ParityMatrix = {
  accounts: ['alpha', 'beta'],
  rows: [
    { kind: 'connector', key: 'url:https://x.test/mcp', label: 'Notion', identity: 'per_account',
      cells: { alpha: 'present', beta: 'missing' } },
    { kind: 'connector', key: 'dir:abc', label: 'Linear', identity: 'shared',
      cells: { alpha: 'present', beta: 'needs_relogin' } },
    { kind: 'connector', key: 'dir:pend', label: 'Slack', identity: 'lifted_pending', server_name: 'slack-tools',
      cells: { alpha: 'present', beta: 'missing' } },
    { kind: 'skill', key: 'skill:lint', label: 'lint', identity: 'shared',
      cells: { alpha: 'present', beta: 'private_copy' } },
  ],
}

const mutate = vi.fn()
const refetch = vi.fn()
const refreshMutate = vi.fn()

function setup(over: Parameters<typeof mutationResult>[0] = {}) {
  vi.mocked(useAccountParity).mockReturnValue(queryResult(MATRIX, { refetch } as never))
  vi.mocked(useRefreshAccountParity).mockReturnValue(mutationResult({ mutate: refreshMutate }) as never)
  vi.mocked(useLiftConnector).mockReturnValue(mutationResult({ mutate, ...over }) as never)
}

beforeEach(() => {
  vi.clearAllMocks()
  setup()
})

describe('AccountParitySection', () => {
  it('renders a table per kind with accounts as column headers and text+icon cells', () => {
    render(<AccountParitySection />)
    const connectors = screen.getByRole('table', { name: 'Connectors' })
    expect(within(connectors).getByRole('columnheader', { name: 'alpha' })).toBeInTheDocument()
    expect(within(connectors).getByRole('columnheader', { name: 'beta' })).toBeInTheDocument()
    expect(within(connectors).getByRole('rowheader', { name: /Notion/ })).toBeInTheDocument()
    expect(screen.getByRole('table', { name: 'Skills' })).toBeInTheDocument()
    expect(screen.queryByRole('table', { name: 'Agents' })).toBeNull()
    expect(screen.getByText('Private copy')).toBeInTheDocument()
    expect(screen.getAllByText('Shared (one sign-in)')).toHaveLength(2)
    expect(screen.getByText('Per account')).toBeInTheDocument()
  })

  it('labels a needs_relogin cell in words', () => {
    render(<AccountParitySection />)
    expect(screen.getByText('Needs re-login')).toBeInTheDocument()
  })

  it('links a missing connector cell to claude.ai with the sign-in note', () => {
    render(<AccountParitySection />)
    const link = screen.getByRole('link', { name: 'Open on claude.ai: Notion for beta' })
    expect(link).toHaveAttribute('href', 'https://claude.ai/settings/connectors')
    expect(link).toHaveAttribute('target', '_blank')
    expect(link).toHaveAttribute('rel', 'noopener noreferrer')
    expect(screen.getAllByText('Sign in to beta on claude.ai first').length).toBeGreaterThan(0)
  })

  it('offers lift only on per-account connectors', () => {
    render(<AccountParitySection />)
    expect(screen.getAllByRole('button', { name: /^Use in all sessions: / })).toHaveLength(1)
    expect(screen.getByRole('button', { name: 'Use in all sessions: Notion' })).toBeInTheDocument()
  })

  it('lifts only after the confirm dialog, then shows the sign-in flow', async () => {
    const user = userEvent.setup()
    mutate.mockImplementation((_v, opts) => opts.onSuccess({ server_name: 'notion', created: true }))
    render(<AccountParitySection />)
    await user.click(screen.getByRole('button', { name: 'Use in all sessions: Notion' }))
    expect(screen.getByText(
      'Every session on every account will use one sign-in for Notion. ' +
      'Accounts connected to a different Notion account will lose that access in ViberPit sessions.',
    )).toBeInTheDocument()
    expect(mutate).not.toHaveBeenCalled()
    const dialog = screen.getByRole('dialog')
    await user.click(within(dialog).getByRole('button', { name: 'Use in all sessions' }))
    expect(mutate).toHaveBeenCalledTimes(1)
    expect(mutate.mock.calls[0][0]).toEqual({ key: 'url:https://x.test/mcp' })
    expect(await screen.findByText('auth-flow:notion')).toBeInTheDocument()
  })

  it('does not lift when the dialog is cancelled', async () => {
    const user = userEvent.setup()
    render(<AccountParitySection />)
    await user.click(screen.getByRole('button', { name: 'Use in all sessions: Notion' }))
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Cancel' }))
    expect(mutate).not.toHaveBeenCalled()
  })

  it('surfaces a lift error on the row', async () => {
    const user = userEvent.setup()
    mutate.mockImplementation((_v, opts) =>
      opts.onError({ detail: { code: 'no_url' } }))
    render(<AccountParitySection />)
    await user.click(screen.getByRole('button', { name: 'Use in all sessions: Notion' }))
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Use in all sessions' }))
    const row = screen.getByRole('rowheader', { name: /Notion/ })
    expect(within(row).queryByRole('alert')).toBeNull()
    expect(screen.getByRole('alert')).toHaveTextContent(/no URL/i)
  })

  it('keeps buttons and errors out of the row header so cells do not re-announce them', async () => {
    const user = userEvent.setup()
    mutate.mockImplementation((_v, opts) => opts.onError({ detail: { code: 'no_url' } }))
    render(<AccountParitySection />)
    expect(screen.getAllByRole('columnheader', { name: 'Actions' })).toHaveLength(2)
    const header = screen.getByRole('rowheader', { name: /Notion/ })
    expect(within(header).queryByRole('button')).toBeNull()
    const tr = header.closest('tr') as HTMLElement
    expect(within(tr).getByRole('button', { name: 'Use in all sessions: Notion' })).toBeInTheDocument()
    await user.click(within(tr).getByRole('button', { name: 'Use in all sessions: Notion' }))
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Use in all sessions' }))
    expect(within(tr).getByRole('alert')).toBeInTheDocument()
  })

  it('shows a lifted-but-unsigned connector as pending with a Finish sign-in action', async () => {
    const user = userEvent.setup()
    render(<AccountParitySection />)
    expect(screen.getByText('Lifted — sign in to finish')).toBeInTheDocument()
    // Not offered a second lift.
    expect(screen.queryByRole('button', { name: 'Use in all sessions: Slack' })).toBeNull()
    expect(screen.queryByText('auth-flow:slack-tools')).toBeNull()
    await user.click(screen.getByRole('button', { name: 'Finish sign-in: Slack' }))
    expect(screen.getByText('auth-flow:slack-tools')).toBeInTheDocument()
  })

  it('Refresh is one-shot: each click fires one refresh request; the query stays refresh-free', async () => {
    const user = userEvent.setup()
    render(<AccountParitySection />)
    expect(vi.mocked(useAccountParity)).toHaveBeenLastCalledWith()
    await user.click(screen.getByRole('button', { name: 'Refresh' }))
    await user.click(screen.getByRole('button', { name: 'Refresh' }))
    expect(refreshMutate).toHaveBeenCalledTimes(2)
    expect(vi.mocked(useAccountParity)).toHaveBeenLastCalledWith()
  })

  it('shows loading and error states', () => {
    vi.mocked(useAccountParity).mockReturnValue(
      queryResult(undefined as never, { data: undefined, isLoading: true } as never))
    const { rerender } = render(<AccountParitySection />)
    expect(screen.getByText('Loading…')).toBeInTheDocument()
    vi.mocked(useAccountParity).mockReturnValue(
      queryResult(undefined as never, { data: undefined, isError: true } as never))
    rerender(<AccountParitySection />)
    expect(screen.getByRole('alert')).toHaveTextContent(/Couldn.t load/)
  })
})
