import { describe, it, expect, beforeEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { JOBS } from '../__fixtures__/jobs'
import { JobsFirstVisitNote } from './JobsFirstVisitNote'
import { JOBS_FIRST_VISIT_KEY } from './jobsFirstVisit'

const SENTENCE =
  'These jobs are on. Act means ViberPit does routine work inside your gates; anything that changes direction waits for you. Turn any job down here.'

const SECOND = 'Right now that means: issues get picked up, red PRs get repaired, and stuck sessions get nudged.'

beforeEach(() => localStorage.clear())

describe('JobsFirstVisitNote', () => {
  it('shows the spec §8 sentence verbatim', () => {
    render(<JobsFirstVisitNote jobs={JOBS} />)
    expect(screen.getByText(SENTENCE)).toBeInTheDocument()
    expect(screen.getByText(SECOND)).toBeInTheDocument()
  })

  it('dismiss persists under viberpit.jobs.firstVisitDismissed', () => {
    expect(JOBS_FIRST_VISIT_KEY).toBe('viberpit.jobs.firstVisitDismissed')
    const { unmount } = render(<JobsFirstVisitNote jobs={JOBS} />)
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }))
    expect(screen.queryByText(SENTENCE)).not.toBeInTheDocument()
    expect(localStorage.getItem('viberpit.jobs.firstVisitDismissed')).toBe('true')
    unmount()
    render(<JobsFirstVisitNote jobs={JOBS} />)
    expect(screen.queryByText(SENTENCE)).not.toBeInTheDocument()
  })

  it('is not shown while every job is Off — "These jobs are on" would be false', () => {
    render(<JobsFirstVisitNote jobs={JOBS.map((j) => ({ ...j, rung: 'Off' as const }))} />)
    expect(screen.queryByText(SENTENCE)).not.toBeInTheDocument()
  })
})
