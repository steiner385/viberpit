import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, within, waitFor } from '@testing-library/react'
import { JOBS } from '../__fixtures__/jobs'
import { UseRecommendedDialog } from './UseRecommendedDialog'

const mutateAsync = vi.fn()
vi.mock('@/api/hooks', () => ({
  useApplyRecommended: () => ({ mutateAsync, isPending: false }),
}))

beforeEach(() => mutateAsync.mockReset())

describe('UseRecommendedDialog', () => {
  it('shows the dry-run diff in engine names and rung words, and applies on confirm', async () => {
    mutateAsync.mockImplementation(async (vars?: { dryRun?: boolean }) => ({
      changes: vars?.dryRun ? [{ id: 'cicd-doctor', before: 'correct', after: 'propose' }] : [],
      failures: [],
    }))
    render(<UseRecommendedDialog jobs={JOBS} />)
    fireEvent.click(screen.getByRole('button', { name: 'Use recommended' }))
    expect(mutateAsync).toHaveBeenCalledWith({ dryRun: true })
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('CI/CD Doctor: Act → Watch')).toBeInTheDocument()
    expect(within(dialog).getByText('You can set this back here at any time.')).toBeInTheDocument()
    expect(mutateAsync).toHaveBeenCalledTimes(1)
    fireEvent.click(within(dialog).getByRole('button', { name: 'Apply' }))
    await waitFor(() => expect(mutateAsync).toHaveBeenCalledTimes(2))
    expect(mutateAsync).toHaveBeenLastCalledWith({})
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })

  it('says "Nothing to change" when every engine is already there', async () => {
    mutateAsync.mockResolvedValue({ changes: [], failures: [] })
    render(<UseRecommendedDialog jobs={JOBS} />)
    fireEvent.click(screen.getByRole('button', { name: 'Use recommended' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText(/Nothing to change/)).toBeInTheDocument()
    expect(within(dialog).queryByRole('button', { name: 'Apply' })).not.toBeInTheDocument()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Close' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(mutateAsync).toHaveBeenCalledTimes(1)
  })
})
