import { describe, expect, it } from 'vitest'

import { ONBOARDING_STEPS, currentStepIndex, currentStepLabel } from '../onboardingSteps'

describe('onboardingSteps', () => {
  it.each([
    ['register', 0], ['await_backfill', 1], ['propose_map', 2],
    ['await_map_pr', 3], ['classify', 4], ['await_triage', 5],
  ] as const)('maps the %s action onto step %i', (type, idx) => {
    expect(currentStepIndex({ type }, 'registered')).toBe(idx)
  })

  it('treats live as every step done, with no current label', () => {
    expect(currentStepIndex({ type: 'live' }, 'live')).toBe(ONBOARDING_STEPS.length)
    expect(currentStepLabel({ type: 'live' }, 'live')).toBeNull()
  })

  it('puts a merged map with nothing indexed on the classify step', () => {
    expect(currentStepLabel({ type: 'needs_human', reason: 'x' }, 'map_merged')).toBe('Classify backlog')
  })

  it('gives no step for an unknown state', () => {
    expect(currentStepIndex({ type: 'needs_human', reason: 'x' }, 'mystery')).toBeNull()
    expect(currentStepIndex({ type: 'unknown' }, 'registered')).toBeNull()
  })
})
