import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, within, waitFor, cleanup } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { ViewportProvider } from '@/shell/useViewport'
import { JOBS } from '../__fixtures__/jobs'
import { JobRow } from './JobRow'
import { changeLine, jobStatusText } from './jobText'

const mutateAsync = vi.fn()
vi.mock('@/api/hooks', () => ({
  useSetJobLevel: () => ({ mutateAsync, isPending: false }),
}))

function mount(job = JOBS[0]!, onOpen = vi.fn()) {
  render(
    <ViewportProvider kiosk={null}>
      <MemoryRouter>
        <div role="list">
          <JobRow job={job} statusText="2 repairing" selected={false} onOpen={onOpen} />
        </div>
      </MemoryRouter>
    </ViewportProvider>,
  )
  return { onOpen }
}

beforeEach(() => {
  mutateAsync.mockReset()
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(new Date('2026-12-11T12:00:00Z'))
})

describe('jobStatusText', () => {
  it('conjugates for a single item', () => {
    expect(jobStatusText({ ...JOBS[0]!, needsYou: 1 }, [])).toContain('1 needs you')
  })

  const automations = [{ id: 'pr-doctor', status: { level: 'idle', text: 'All green' } }] as never

  it('leads with how many need you, then the engine status', () => {
    expect(jobStatusText(JOBS[0]!, automations)).toBe('3 need you · All green')
  })

  it('says nothing extra when nothing needs you', () => {
    expect(jobStatusText({ ...JOBS[0]!, needsYou: 0 }, automations)).toBe('All green')
    expect(jobStatusText({ ...JOBS[0]!, needsYou: null }, automations)).toBe('All green')
  })
})

describe('JobRow', () => {
  it('renders the label, status, holding-back line, Custom chip and last action', () => {
    mount()
    expect(screen.getByRole('button', { name: 'Open job Land PRs' })).toBeInTheDocument()
    expect(screen.getByText('2 repairing')).toBeInTheDocument()
    const held = screen.getByText('Held back: CI auto-repair waits for you')
    // Body contrast, never faint (spec §10: the anti-lie line).
    expect(held).toHaveClass('text-ink')
    expect(held).not.toHaveClass('text-ink-muted')
    // On the row it describes, by engine NAME, never id.
    expect(screen.getByText('Custom: Deploy monitor')).toBeInTheDocument()
    expect(screen.queryByText(/cicd-doctor/)).not.toBeInTheDocument()
    expect(screen.getByText(/rebased #3731/)).toBeInTheDocument()
    expect(screen.getByText(/4m ago/)).toBeInTheDocument()
  })

  it('shows the job name as row text, with the dial a fixed narrow control beside it', () => {
    mount()
    const row = screen.getByRole('listitem')
    // Text content, not just the open button's aria-label ("Open job Land PRs").
    const label = within(row).getByText('Land PRs', { selector: 'span' })
    const dial = within(row).getByRole('combobox', { name: 'Land PRs level' })
    expect(dial).toHaveClass('w-24', 'shrink-0')
    expect(dial).not.toHaveClass('w-full')
    // The name and the dial share the row's first line; status lines follow it.
    const firstLine = screen.getByTestId('card-identity')
    expect(firstLine).toContainElement(label)
    expect(firstLine).toContainElement(dial)
    expect(firstLine.compareDocumentPosition(within(row).getByText('2 repairing')) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })

  it('offers only the available rungs', () => {
    mount(JOBS[1]!)
    const select = screen.getByRole('combobox', { name: 'Report problems level' })
    expect(within(select).getAllByRole('option').map((o) => o.textContent)).toEqual(['Off', 'Watch'])
    expect(select).toHaveValue('Watch')
  })

  it('omits the holding-back line, Custom chip and last action when there are none', () => {
    mount(JOBS[1]!)
    expect(screen.queryByText(/Held back/)).not.toBeInTheDocument()
    expect(screen.queryByText(/Custom:/)).not.toBeInTheDocument()
    expect(screen.queryByText(/ago/)).not.toBeInTheDocument()
  })

  it('says "no actions yet" when the job has never acted', () => {
    mount(JOBS[1]!)
    expect(screen.getByText('no actions yet')).toBeInTheDocument()
    cleanup()
    mount()
    expect(screen.queryByText('no actions yet')).not.toBeInTheDocument()
  })

  it('the rail takes the needs-you tone only when something needs you', () => {
    mount()
    expect(screen.getByTestId('row-job:prs').querySelector('.bg-warning')).not.toBeNull()
    cleanup()
    mount({ ...JOBS[0]!, needsYou: 0 })
    expect(screen.getByTestId('row-job:prs').querySelector('.bg-warning')).toBeNull()
    cleanup()
    mount({ ...JOBS[0]!, needsYou: null })
    expect(screen.getByTestId('row-job:prs').querySelector('.bg-warning')).toBeNull()
  })

  it('the dial confirm says it can be set back', async () => {
    vi.useRealTimers()
    mutateAsync.mockResolvedValue({ changes: [{ id: 'pr-doctor', before: 'auto', after: 'off' }], failures: [] })
    mount()
    fireEvent.change(screen.getByRole('combobox', { name: 'Land PRs level' }), { target: { value: 'Off' } })
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('You can set this back here at any time.')).toBeInTheDocument()
  })

  it('previews the change and writes only on confirm', async () => {
    vi.useRealTimers()
    mutateAsync.mockImplementation(async ({ dryRun }: { dryRun?: boolean }) => ({
      changes: dryRun ? [{ id: 'pr-doctor', before: 'auto', after: 'propose' }, { id: 'cicd-doctor', before: 'correct', after: 'propose' }] : [],
      failures: [],
    }))
    const { onOpen } = mount()
    fireEvent.change(screen.getByRole('combobox', { name: 'Land PRs level' }), { target: { value: 'Suggest' } })
    expect(mutateAsync).toHaveBeenCalledWith({ jobId: 'prs', level: 'Suggest', dryRun: true })
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('PR doctor: Act → Suggest')).toBeInTheDocument()
    expect(within(dialog).getByText('CI/CD Doctor: Act → Watch')).toBeInTheDocument()
    expect(mutateAsync).toHaveBeenCalledTimes(1)
    fireEvent.click(within(dialog).getByRole('button', { name: 'Set to Suggest' }))
    await waitFor(() => expect(mutateAsync).toHaveBeenCalledWith({ jobId: 'prs', level: 'Suggest' }))
    expect(mutateAsync).toHaveBeenCalledTimes(2)
    // Using the dial never opens the row.
    expect(onOpen).not.toHaveBeenCalled()
  })

  it('an empty plan says nothing to change and writes nothing on confirm', async () => {
    vi.useRealTimers()
    mutateAsync.mockResolvedValue({ changes: [], failures: [] })
    mount()
    fireEvent.change(screen.getByRole('combobox', { name: 'Land PRs level' }), { target: { value: 'Suggest' } })
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('Nothing to change.')).toBeInTheDocument()
    expect(within(dialog).queryByRole('button', { name: /Set to/ })).not.toBeInTheDocument()
    fireEvent.click(within(dialog).getByRole('button', { name: 'OK' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(mutateAsync).toHaveBeenCalledTimes(1)
  })

  it('a same-level change says what changes instead of "Watch → Watch"', async () => {
    vi.useRealTimers()
    mutateAsync.mockResolvedValue({
      changes: [{ id: 'deploy-monitor', before: 'watch', after: 'file' }],
      failures: [],
    })
    mount()
    fireEvent.change(screen.getByRole('combobox', { name: 'Land PRs level' }), { target: { value: 'Watch' } })
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('Deploy monitor: stays Watch, switches to its recommended setting')).toBeInTheDocument()
    expect(within(dialog).queryByText(/Watch → Watch/)).not.toBeInTheDocument()
    // Away from the recommendation, same rung: still not a no-op.
    const monitor = { ...JOBS[0]!.engines[2]!, mode: 'file' }
    expect(changeLine([monitor], { id: 'deploy-monitor', before: 'file', after: 'watch' }))
      .toBe('Deploy monitor: stays Watch, changes how it works at that level')
  })

  it('cancel writes nothing', async () => {
    vi.useRealTimers()
    mutateAsync.mockResolvedValue({ changes: [{ id: 'pr-doctor', before: 'auto', after: 'off' }], failures: [] })
    mount()
    fireEvent.change(screen.getByRole('combobox', { name: 'Land PRs level' }), { target: { value: 'Off' } })
    const dialog = await screen.findByRole('dialog')
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(mutateAsync).toHaveBeenCalledTimes(1)
  })
})
