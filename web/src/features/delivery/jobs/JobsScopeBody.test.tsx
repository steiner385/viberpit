import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import type { Job } from '@/api/automations'
import { ViewportProvider } from '@/shell/useViewport'
import { JOBS } from '../__fixtures__/jobs'
import { JobsScopeBody } from './JobsScopeBody'
import { allAtRecommended } from './jobText'

let jobs: Job[] = JOBS
vi.mock('@/api/hooks', () => ({
  useJobs: () => ({ data: jobs, isLoading: false, isError: false, refetch: vi.fn() }),
  useApplyRecommended: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useSetJobLevel: () => ({ mutateAsync: vi.fn(), isPending: false }),
}))

/** Every engine moved to its recommendation, enabled. */
const recommended = (js: readonly Job[]): Job[] => js.map((j) => ({
  ...j, custom: [],
  engines: j.engines.map((e) => ({ ...e, mode: e.recommendedMode, rung: e.recommendedRung, custom: false })),
}))

function mount() {
  render(
    <ViewportProvider kiosk={null}>
      <MemoryRouter>
        <JobsScopeBody automations={[]} selectedKey={null} onOpen={vi.fn()} />
      </MemoryRouter>
    </ViewportProvider>,
  )
}

beforeEach(() => {
  localStorage.clear()
  jobs = JOBS
})

describe('allAtRecommended', () => {
  it('needs every engine at its recommended mode AND rung', () => {
    expect(allAtRecommended(JOBS)).toBe(false) // deploy-monitor sits at watch, not file
    const at = recommended(JOBS)
    expect(allAtRecommended(at)).toBe(true)
    // A disabled engine reads Off even when it still holds its recommended mode.
    const disabled = at.map((j, i) => i === 0
      ? { ...j, engines: j.engines.map((e, k) => k === 0 ? { ...e, rung: 'Off' as const } : e) }
      : j)
    expect(allAtRecommended(disabled)).toBe(false)
  })
})

describe('JobsScopeBody — Use recommended', () => {
  it('is offered below the first-visit note when an engine is off its recommendation', () => {
    mount()
    const button = screen.getByRole('button', { name: 'Use recommended' })
    const note = screen.getByText(/^These jobs are on\./)
    expect(note.compareDocumentPosition(button) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })

  it('is not offered when every engine is already at its recommendation', () => {
    jobs = recommended(JOBS)
    mount()
    expect(screen.getByRole('list', { name: 'Jobs' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Use recommended' })).toBeNull()
  })
})
