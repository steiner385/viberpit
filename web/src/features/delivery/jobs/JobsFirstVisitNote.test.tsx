import { describe, it, expect, beforeEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import type { Job, JobEngine } from '@/api/automations'
import { JOBS } from '../__fixtures__/jobs'
import { JobsFirstVisitNote } from './JobsFirstVisitNote'
import { JOBS_FIRST_VISIT_KEY } from './jobsFirstVisit'

const SENTENCE =
  'These jobs are on. Act means ViberPit does routine work inside your gates; anything that changes direction waits for you. Turn any job down here.'

const ALL_THREE = 'Right now that means: issues get picked up, red PRs get repaired, and stuck sessions get nudged.'

beforeEach(() => localStorage.clear())

const engine = (id: string, mode: string, rung: JobEngine['rung']): JobEngine => ({
  id, name: id, mode, rung, recommendedMode: mode, recommendedRung: rung, custom: false,
  rungs: { off: 'Off', [mode]: rung },
})

function job(id: string, rung: Job['rung'], engines: JobEngine[], autoDispatchProducts: number | null = null): Job {
  return {
    id, label: id, promise: '', rung, available: ['Off', rung], custom: [], heldBack: [],
    engines, lastAction: null, needsYou: null, autoDispatchProducts,
  }
}

/** The three jobs a clause reads, each at the level that makes its clause true. */
function jobs({ pickup = true, repair = true, nudge = true } = {}): Job[] {
  return [
    job('work', pickup ? 'Act' : 'Watch',
      [engine('backlog-runner', pickup ? 'on' : 'off', pickup ? 'Act' : 'Off'),
       engine('capacity-governor', 'monitor', 'Watch')], 2),
    job('prs', 'Act', [engine('pr-doctor', repair ? 'auto' : 'propose', repair ? 'Act' : 'Suggest')]),
    job('sessions', 'Act', [engine('autopilot', nudge ? 'auto' : 'propose', nudge ? 'Act' : 'Suggest')]),
  ]
}

const note = () => screen.queryByText(/^Right now that means/)

describe('JobsFirstVisitNote', () => {
  it('shows the spec §8 sentence verbatim as the title, the current effects beneath it', () => {
    render(<JobsFirstVisitNote jobs={jobs()} />)
    const title = screen.getByText(SENTENCE)
    expect(title.tagName).toBe('P')
    expect(title).not.toContainElement(note())
    expect(note()).toHaveTextContent(ALL_THREE)
  })

  it('says issues get picked up only while the runner acts and some product dispatches automatically', () => {
    const { unmount } = render(<JobsFirstVisitNote jobs={jobs({ pickup: false })} />)
    expect(note()).toHaveTextContent('Right now that means: red PRs get repaired and stuck sessions get nudged.')
    unmount()
    const noProducts = jobs().map((j) => (j.id === 'work' ? { ...j, autoDispatchProducts: 0 } : j))
    render(<JobsFirstVisitNote jobs={noProducts} />)
    expect(note()).not.toHaveTextContent('issues get picked up')
  })

  it('says red PRs get repaired only while PR Doctor repairs on its own', () => {
    render(<JobsFirstVisitNote jobs={jobs({ repair: false })} />)
    expect(note()).toHaveTextContent('Right now that means: issues get picked up and stuck sessions get nudged.')
  })

  it('says stuck sessions get nudged only while Autopilot acts on its own', () => {
    render(<JobsFirstVisitNote jobs={jobs({ nudge: false, repair: false })} />)
    expect(note()).toHaveTextContent('Right now that means: issues get picked up.')
  })

  it('omits the line when nothing it names is happening', () => {
    render(<JobsFirstVisitNote jobs={jobs({ pickup: false, repair: false, nudge: false })} />)
    expect(screen.getByText(SENTENCE)).toBeInTheDocument()
    expect(note()).toBeNull()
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
