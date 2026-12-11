import { describe, it, expect, vi } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import type { Automation } from '@/api/automations'
import { JOBS } from '../__fixtures__/jobs'
import { AUTOMATIONS } from '../__fixtures__/automations'
import { JobDetail } from './JobDetail'

vi.mock('@/api/hooks', () => ({
  useSetJobLevel: () => ({ mutateAsync: vi.fn(), isPending: false }),
}))

const CICD: Automation = {
  ...AUTOMATIONS[0]!, id: 'cicd-doctor', name: 'CI/CD Doctor', status: { text: 'CI green', level: 'idle', counts: null },
}

function mount() {
  render(
    <MemoryRouter>
      <JobDetail job={JOBS[0]!} automations={[...AUTOMATIONS, CICD]} />
    </MemoryRouter>,
  )
}

describe('JobDetail', () => {
  it('shows the promise, the dial and the holding-back line', () => {
    mount()
    expect(screen.getByText(JOBS[0]!.promise)).toBeInTheDocument()
    expect(screen.getByRole('combobox', { name: 'Land PRs level' })).toHaveValue('Act')
    expect(screen.getByText('holding back: CI auto-repair waits for you')).toHaveClass('text-ink')
  })

  it('tabulates the engines under exactly Engine · Recommended · Current · Status, then Advanced', () => {
    mount()
    const table = screen.getByRole('table', { name: 'Engines' })
    expect(within(table).getAllByRole('columnheader').map((h) => h.textContent)).toEqual(
      ['Engine', 'Recommended', 'Current', 'Status', 'Advanced'],
    )
    const rows = within(table).getAllByRole('row').slice(1)
    expect(within(rows[0]!).getAllByRole('cell').map((c) => c.textContent)).toEqual(
      ['PR doctor', 'Act', 'Act', '2 PRs failing', 'Advanced ›'],
    )
    expect(within(rows[1]!).getAllByRole('cell').map((c) => c.textContent)).toEqual(
      ['CI/CD Doctor', 'Watch', 'Act', 'CI green', 'Advanced ›'],
    )
    // The server's `custom` flag — what makes the job Custom — is highlighted.
    expect(rows[1]).toHaveAttribute('data-custom', 'true')
    expect(rows[0]).not.toHaveAttribute('data-custom')
    // Two modes on one rung: equal words, so the row says what differs.
    expect(rows[2]).toHaveAttribute('data-custom', 'true')
    expect(within(rows[2]!).getByText('same level, different setting')).toBeInTheDocument()
    expect(within(rows[1]!).queryByText('same level, different setting')).not.toBeInTheDocument()
    // No mode ids anywhere in the table.
    expect(table.textContent).not.toMatch(/correct|propose|auto\b/)
  })

  it('a dial turned below the recommendation is not Custom: no highlight', () => {
    // Land PRs at Suggest: PR doctor writes `propose` (below its recommended
    // `auto`) and the server reports it not custom.
    const job = {
      ...JOBS[0]!, rung: 'Suggest' as const, custom: [],
      engines: [{ ...JOBS[0]!.engines[0]!, mode: 'propose', rung: 'Suggest' as const, custom: false }],
    }
    render(<MemoryRouter><JobDetail job={job} automations={AUTOMATIONS} /></MemoryRouter>)
    const row = within(screen.getByRole('table', { name: 'Engines' })).getAllByRole('row')[1]!
    expect(row).not.toHaveAttribute('data-custom')
    expect(screen.queryByText(/Custom:/)).not.toBeInTheDocument()
  })

  it('Advanced › opens the engine\'s own page', () => {
    mount()
    const link = screen.getByRole('link', { name: 'Advanced settings for CI/CD Doctor' })
    expect(link).toHaveAttribute('href', '/delivery/automations/cicd-doctor')
  })
})
