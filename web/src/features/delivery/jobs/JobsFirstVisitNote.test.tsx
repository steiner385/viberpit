import { describe, it, expect, beforeEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { JobsFirstVisitNote } from './JobsFirstVisitNote'
import { JOBS_FIRST_VISIT_KEY } from './jobsFirstVisit'

const SENTENCE =
  'These jobs are on. Act means ViberPit does routine work inside your gates; anything that changes direction waits for you. Turn any job down here.'

beforeEach(() => localStorage.clear())

describe('JobsFirstVisitNote', () => {
  it('shows the spec §8 sentence verbatim', () => {
    render(<JobsFirstVisitNote />)
    expect(screen.getByText(SENTENCE)).toBeInTheDocument()
  })

  it('dismiss persists under viberpit.jobs.firstVisitDismissed', () => {
    expect(JOBS_FIRST_VISIT_KEY).toBe('viberpit.jobs.firstVisitDismissed')
    const { unmount } = render(<JobsFirstVisitNote />)
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }))
    expect(screen.queryByText(SENTENCE)).not.toBeInTheDocument()
    expect(localStorage.getItem('viberpit.jobs.firstVisitDismissed')).toBe('true')
    unmount()
    render(<JobsFirstVisitNote />)
    expect(screen.queryByText(SENTENCE)).not.toBeInTheDocument()
  })
})
