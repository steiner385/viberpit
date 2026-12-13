import { describe, it, expect, vi } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import type { Automation } from '@/api/automations'
import { JOBS } from '../__fixtures__/jobs'
import { AUTOMATIONS } from '../__fixtures__/automations'
import { JobDetail } from './JobDetail'

const inbox = vi.hoisted(() => ({
  clusters: {
    clusters: [{
      id: 'c1', title: 'Composer loses the draft', count: 2, category: 'bug', impact: 'high',
      firstReported: null, lastReported: null, themed: true, fingerprints: [], possiblyFixed: [],
      members: [],
    }],
    total: 2, llm: 'done', digest: { count: 0, reports: [] },
  } as unknown,
  errors: [
    { id: 'e1', title: 'KeyError in pm_sync', subtitle: '3 times today', url: null, actions: [] },
    { id: 'e2', title: 'Muted: retry storm', actions: [], kind: 'maintenance' },
  ] as unknown[],
  events: {
    'session-feedback': [
      { ts: '2026-12-11T10:00:00Z', level: 'info', kind: 'filed', summary: 'filed #41: Draft lost',
        target: 'r1', sessionId: null, detail: { url: 'https://github.com/o/r/issues/41' } },
      { ts: '2026-12-11T11:00:00Z', level: 'warn', kind: 'file_failed', summary: 'issue create failed',
        target: 'r2', sessionId: null, detail: null },
    ],
    'error-triage': [
      { ts: '2026-12-11T12:00:00Z', level: 'info', kind: 'regressed', summary: 'filed #42: KeyError again',
        target: 'fp', sessionId: null, detail: { url: 'https://github.com/o/r/issues/42' } },
    ],
  } as Record<string, unknown[]>,
  seen: [] as string[],
  eventCalls: [] as { id: string; kind?: string; limit?: number }[],
  eventsFail: false,
}))

vi.mock('@/api/hooks', () => ({
  useSetJobLevel: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useFeedbackClusters: (id: string) => {
    inbox.seen.push(id)
    return { data: inbox.clusters, isLoading: false, isError: false }
  },
  // The server filters by kind (`GET …/events?kind=`); the fake does the same, so a
  // busy engine's other events can never crowd its filings out of the page.
  useAutomationEvents: (id: string, _enabled?: boolean, params?: { kind?: string; limit?: number }) => {
    inbox.eventCalls.push({ id, ...params })
    if (inbox.eventsFail) return { data: undefined, isLoading: false, isError: true }
    const all = (inbox.events[id] ?? []) as { kind: string }[]
    return { data: params?.kind ? all.filter((e) => e.kind === params.kind) : all, isLoading: false, isError: false }
  },
  useAutomationActionable: (id: string) => {
    inbox.seen.push(id)
    return { data: inbox.errors, isLoading: false, isError: false }
  },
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
    expect(screen.getByText('Held back: CI auto-repair waits for you')).toHaveClass('text-ink')
  })

  it('states what each running engine may do now, in the engine\'s own words, and nothing for the rest', () => {
    mount()
    const list = screen.getByRole('list', { name: 'What it may do now' })
    expect(within(list).getByText('PR doctor: Repairs eligible PRs within configured permissions.')).toBeInTheDocument()
    // Engines whose mode has no description say nothing rather than a guess.
    expect(within(list).getAllByRole('listitem')).toHaveLength(1)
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
      ['CI/CD Doctor', 'Watch', 'Watch', 'CI green', 'Advanced ›'],
    )
    // The server's `custom` flag — what makes the job Custom — is highlighted.
    expect(rows[1]).not.toHaveAttribute('data-custom')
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
    expect(link).toHaveAttribute('href', '/delivery/automations/cicd-doctor?from=prs')
  })

  it('Report problems lists session reports and runtime errors in one tagged list', () => {
    const problems = JOBS.find((j) => j.id === 'problems')!
    render(<MemoryRouter><JobDetail job={problems} automations={AUTOMATIONS} /></MemoryRouter>)
    expect(inbox.seen).toEqual(expect.arrayContaining(['session-feedback', 'error-triage']))
    const list = screen.getByRole('list', { name: 'Problems' })
    const rows = within(list).getAllByRole('listitem')
    // Decisions only: settled housekeeping (a muted signature) is not a problem.
    expect(rows).toHaveLength(2)
    expect(within(rows[0]!).getByText('Session report')).toBeInTheDocument()
    expect(within(rows[0]!).getByText('Composer loses the draft')).toBeInTheDocument()
    expect(within(rows[0]!).getByText('2 reports')).toBeInTheDocument()
    expect(within(rows[0]!).getByRole('link')).toHaveAttribute(
      'href', '/delivery/automations/session-feedback?tab=needs-you')
    expect(within(rows[1]!).getByText('Runtime error')).toBeInTheDocument()
    expect(within(rows[1]!).getByText('KeyError in pm_sync')).toBeInTheDocument()
    expect(within(rows[1]!).getByRole('link')).toHaveAttribute(
      'href', '/delivery/automations/error-triage?tab=needs-you')
    // Then what was filed, newest first, from both sources, each to its issue.
    const filed = within(screen.getByRole('list', { name: 'Filed' })).getAllByRole('listitem')
    expect(filed).toHaveLength(2)   // a failed file is not filed
    expect(within(filed[0]!).getByText('Runtime error')).toBeInTheDocument()
    expect(within(filed[0]!).getByText('filed #42: KeyError again')).toBeInTheDocument()
    expect(within(filed[0]!).getByRole('link')).toHaveAttribute('href', 'https://github.com/o/r/issues/42')
    expect(within(filed[1]!).getByText('Session report')).toBeInTheDocument()
    expect(within(filed[1]!).getByRole('link')).toHaveAttribute('href', 'https://github.com/o/r/issues/41')
  })

  it('reads filed history by kind, so a busy engine cannot crowd its filings out', () => {
    inbox.eventCalls = []
    const problems = JOBS.find((j) => j.id === 'problems')!
    render(<MemoryRouter><JobDetail job={problems} automations={AUTOMATIONS} /></MemoryRouter>)
    const asked = inbox.eventCalls.map((c) => `${c.id}:${c.kind}`)
    expect(new Set(asked)).toEqual(new Set([
      'session-feedback:filed', 'session-feedback:regressed', 'error-triage:filed', 'error-triage:regressed',
    ]))
    expect(inbox.eventCalls.every((c) => c.limit === 10)).toBe(true)
  })

  it('says so when the filed history cannot load', () => {
    inbox.eventsFail = true
    try {
      const problems = JOBS.find((j) => j.id === 'problems')!
      render(<MemoryRouter><JobDetail job={problems} automations={AUTOMATIONS} /></MemoryRouter>)
      expect(screen.getByText('Could not load the filed issues.')).toBeInTheDocument()
      expect(screen.queryByRole('list', { name: 'Filed' })).not.toBeInTheDocument()
    } finally {
      inbox.eventsFail = false
    }
  })

  it('other jobs show no problems inbox', () => {
    mount()
    expect(screen.queryByRole('list', { name: 'Problems' })).not.toBeInTheDocument()
  })
})
