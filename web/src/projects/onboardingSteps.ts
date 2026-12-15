/**
 * The onboarding ladder as the operator sees it (#3797): one labelled step per
 * action the backend engine (`server/pm/onboarding.py:next_onboarding_action`)
 * can return, in order. This is presentation only — the engine still decides
 * which action is next; the UI maps that action onto a step so the operator can
 * see where the product is and what comes after, without reading docs.
 */
import type { OnboardingAction } from '@/api/pm'
import { ROADMAP } from '@/features/products/vocab'

export interface OnboardingStep {
  /** The engine action that means "this step is the current one". */
  action: OnboardingAction['type']
  label: string
  /** One line: what the step is, and whether the operator has to act. */
  detail: string
}

export const ONBOARDING_STEPS: readonly OnboardingStep[] = [
  { action: 'register', label: 'Register', detail: 'Attach at least one repository to the product.' },
  { action: 'await_backfill', label: 'Sync backlog', detail: 'ViberPit copies each repository’s issues and PRs. This runs on its own.' },
  {
    action: 'propose_map', label: 'Propose capability map',
    detail: 'You start this step. A session reads the backlog and opens a PR with a draft capability map.',
  },
  { action: 'await_map_pr', label: 'Merge the map PR', detail: 'You review the drafted map on GitHub, edit it if needed, and merge it.' },
  { action: 'classify', label: 'Classify backlog', detail: 'Sort the open items under the capabilities in the merged map.' },
  { action: 'await_triage', label: 'Triage and go live', detail: `Accept or reject the proposals in the ${ROADMAP.inbox}, then go live.` },
]

/** Steps already done once the product is live: all of them. */
const LIVE = ONBOARDING_STEPS.length

/**
 * Index into `ONBOARDING_STEPS` of the step the product is on; `LIVE`
 * (= length) once it is live, and `null` when the engine gives no step (an
 * unknown state). For `needs_human` the step comes from the state: the only
 * such case the engine returns for a known state is a merged map with no
 * capabilities indexed, which blocks the classify step.
 */
export function currentStepIndex(action: OnboardingAction, state: string): number | null {
  if (action.type === 'live') return LIVE
  const i = ONBOARDING_STEPS.findIndex((s) => s.action === action.type)
  if (i >= 0) return i
  if (action.type === 'needs_human' && (state === 'map_merged' || state === 'classifying')) {
    return ONBOARDING_STEPS.findIndex((s) => s.action === 'classify')
  }
  return null
}

/** The label of the step the product is on, for copy elsewhere that has to
 *  name the next step (e.g. the locked Automation card). Null when none. */
export function currentStepLabel(action: OnboardingAction, state: string): string | null {
  const i = currentStepIndex(action, state)
  return i === null || i >= LIVE ? null : ONBOARDING_STEPS[i].label
}

/** The anchor the wizard renders under, so other surfaces can link to it. */
export const ONBOARDING_ANCHOR = 'onboarding'
