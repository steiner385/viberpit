// ViberPit blend test (spec §6): PrRow session label + Fix action. Not a plotroom port.
import { render, screen, fireEvent } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { MemoryRouter } from 'react-router-dom'
import { InteractionProvider } from '@/shell/InteractionContext'
import { ApiBaseProvider } from '../ApiBaseContext'
import { PrRow } from '../PrRow'
import type { PrView } from '../types'

const pr = (over: Partial<PrView> = {}): PrView => ({
  repo: 'o/r', number: 7, title: 'fix auth', url: 'https://x/pull/7',
  stage: { stage: 'ci', substate: null, percent: null, etaSeconds: null,
           etaRangeSeconds: null, overdue: false },
  queueAheadCount: null, checks: [], groupChecks: null, mergeEtaSim: null,
  session: { id: 's1', name: 'fix-auth', fixable: false },
  ...over,
})

const wrap = (ui: React.ReactNode) => render(
  <MemoryRouter><ApiBaseProvider base="/api/pipeline">{ui}</ApiBaseProvider></MemoryRouter>)

describe('PrRow ViberPit extras', () => {
  it('shows the session label linking to the session', () => {
    wrap(<PrRow pr={pr()} hasDeploy={false} queueCulprit={null} />)
    const link = screen.getByRole('link', { name: /fix-auth/ })
    expect(link).toHaveAttribute('href', '/sessions/s1')
  })
  it('shows Fix only when fixable, and calls onFixPr', () => {
    const onFix = vi.fn()
    wrap(<PrRow pr={pr({ session: { id: 's1', name: 'fix-auth', fixable: true } })}
                hasDeploy={false} queueCulprit={null} onFixPr={onFix} />)
    fireEvent.click(screen.getByRole('button', { name: 'Fix' }))
    expect(onFix).toHaveBeenCalledWith('s1', 7)
  })
  it('renders no session UI when session is null', () => {
    wrap(<PrRow pr={pr({ session: null })} hasDeploy={false} queueCulprit={null} />)
    expect(screen.queryByRole('link', { name: /fix-auth/ })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Fix' })).toBeNull()
  })
  // #1408 FR-G10.8: the row itself refuses Fix on a read-only display, so a
  // caller that still threads `onFixPr` through cannot put a mutation on a wall.
  it('does not render Fix when not interactive, even with onFixPr and a fixable session', () => {
    const onFix = vi.fn()
    wrap(
      <InteractionProvider interactive={false}>
        <PrRow pr={pr({ session: { id: 's1', name: 'fix-auth', fixable: true } })}
               hasDeploy={false} queueCulprit={null} onFixPr={onFix} />
      </InteractionProvider>,
    )
    // Lower bound: the row and its session label rendered.
    expect(screen.getByRole('link', { name: /fix-auth/ })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Fix' })).toBeNull()
  })

  // KinDash#22707: PR Doctor's fix session never authored the branch, so the row
  // showed no session while the doctor was re-running a flaky job.
  const fixSession = { id: 'fx1', name: 'pr-doctor fix o/r#7', origin: 'pr-doctor',
                       status: 'working', startedAt: '2026-12-10T17:18:00Z' }
  it('links a live fix session and says who is fixing', () => {
    wrap(<PrRow pr={pr({ session: null, fixSession })} hasDeploy={false} queueCulprit={null} />)
    const link = screen.getByRole('link', { name: /PR doctor fixing · since/ })
    expect(link).toHaveAttribute('href', '/sessions/fx1')
  })
  it('hides the manual Fix while an automation is already fixing', () => {
    wrap(<PrRow pr={pr({ session: { id: 's1', name: 'fix-auth', fixable: true }, fixSession })}
                hasDeploy={false} queueCulprit={null} onFixPr={vi.fn()} />)
    expect(screen.queryByRole('button', { name: 'Fix' })).toBeNull()
    expect(screen.getByRole('link', { name: /fix-auth/ })).toBeInTheDocument()
  })
  it('a retrying row names the running re-run even when it is advisory', () => {
    wrap(<PrRow pr={pr({ session: null, stage: { stage: 'ci', substate: 'retrying', percent: null,
                  etaSeconds: null, etaRangeSeconds: null, overdue: true },
                  checks: [{ name: 'pr-affected-tests', status: 'IN_PROGRESS', conclusion: null,
                    isRequired: false, workflowName: 'CI', elapsedSeconds: 1980, expectedSeconds: 1500,
                    url: null, expectedLowSeconds: null, expectedHighSeconds: null, waitKind: null,
                    blockedOn: null, waitingSeconds: null, expectedRunnerWaitSeconds: null,
                    flakeRatePct: null, likelyFlake: false }] })}
                hasDeploy={false} queueCulprit={null} />)
    expect(screen.getByText(/CI retrying · pr-affected-tests running 33m/)).toBeInTheDocument()
    expect(screen.getByText('overdue')).toBeInTheDocument()
  })
})
