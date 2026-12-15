/**
 * Onboarding wizard (PM product layer, phase 2): a VIEW over the onboarding
 * engine (design §5). It renders the next action for the product's current
 * onboarding_state as a small set of controls + a one-line status. It is not
 * authoritative — the backend engine decides; this only presents.
 */
import { Link } from 'react-router-dom'

import {
  useAdvanceLive, useAdvanceMap, useAutomations, useClassify, useOnboarding, useProject, useProposeConstitution, useProposeMap,
  useTriage,
} from '@/api/hooks'
import type { OnboardingAction, OnboardingCounts, OnboardingMapPr } from '@/api/pm'
import { extractMutationErrorMessage } from '@/api/queryClient'
import { ROADMAP, onboardingStateLabel } from '@/features/products/vocab'
import { pendingProposals } from '@/features/roadmap/inbox/triageSelectors'
import { inboxPath } from '@/features/roadmap/roadmapNavState'
import { cn } from '@/lib/utils'
import { Button } from '@/ui/Button'

import { ONBOARDING_ANCHOR, ONBOARDING_STEPS, currentStepIndex } from './onboardingSteps'

function InlineError({ error, fallback }: { error: unknown; fallback: string }) {
  return (
    <p role="alert" className="text-sm text-danger">
      {extractMutationErrorMessage(error, fallback)}
    </p>
  )
}

function AwaitMapPr({ slug, mapPr }: { slug: string; mapPr: OnboardingMapPr | null }) {
  const advance = useAdvanceMap()
  const proposeMap = useProposeMap()
  return (
    <>
      <span className="text-sm text-ink-muted">Review and merge the capability-map PR, then continue.</span>
      {mapPr && (
        <a className="text-sm text-accent underline" href={mapPr.url} target="_blank" rel="noreferrer">
          Open the capability-map PR ↗
        </a>
      )}
      <div className="flex flex-wrap gap-2">
        <Button variant="secondary" size="sm" disabled={advance.isPending}
                onClick={() => advance.mutate(slug)}>
          {advance.isPending ? 'Continuing…' : 'Map merged → continue'}
        </Button>
        <Button variant="secondary" size="sm" disabled={proposeMap.isPending}
                onClick={() => proposeMap.mutate(slug)}
                title="The synthesis session may have died without opening a PR">
          {proposeMap.isPending ? 'Proposing…' : 'Propose again'}
        </Button>
      </div>
      {advance.isError && <InlineError error={advance.error} fallback="Could not continue" />}
      {proposeMap.isError && (
        <InlineError error={proposeMap.error} fallback="Could not propose the map" />
      )}
    </>
  )
}

function AwaitTriage({ slug, counts }: { slug: string; counts: OnboardingCounts }) {
  const advance = useAdvanceLive()
  // Same query (and cache entry) as the product page around the wizard.
  const { data: project } = useProject(slug)
  const { data: automations } = useAutomations()
  const n = counts.pendingProposalCount
  // Going live sets Keep work moving to Act only when the owner never chose a
  // level (automation-jobs spec §7), and the Backlog Runner picks issues up only
  // while it is itself on. The line is shown only when both hold — a stored
  // choice (even Off) is kept, and announcing pickup by a stopped runner is false.
  // "On" is the server's published `paused`; unknown says nothing.
  // #3797 item 4: proposals classified before the map existed all come back
  // "no fit". Unpolled — the Inbox column owns this key's interval.
  const { data: proposals } = useTriage(slug, { poll: false })
  const noFit = proposals ? pendingProposals(proposals).filter((p) => !p.proposedFeatureSlug).length : 0
  const runner = automations?.find((a) => a.id === 'backlog-runner')
  const startsDispatching = project !== undefined && project.automationPolicy?.dispatch === undefined
    && runner?.paused === false
  return (
    <>
      <span className="text-sm text-ink-muted">Drain the triage queue, then go live.</span>
      {/* The queue is the Roadmap section's Inbox scope, narrowed to this
          product (finish-line row 3) — there is no Triage page to send them to. */}
      <Link className="text-sm text-accent underline" to={inboxPath({ product: slug })}>
        {n === 0
          ? `Open the ${ROADMAP.inbox} →`
          : `Review ${n} proposal${n === 1 ? '' : 's'} in the ${ROADMAP.inbox} →`}
      </Link>
      {noFit > 0 && (
        <p className="text-sm text-warning" data-testid="onboarding-no-fit-nudge">
          {noFit} proposal{noFit === 1 ? '' : 's'} came back with no capability fit. Any made before
          the map was merged were judged against no map at all: re-check {noFit === 1 ? 'it' : 'them'} against
          the merged map in the {ROADMAP.inbox} before going live.
        </p>
      )}
      <div className="flex flex-wrap gap-2">
        <Button variant="secondary" size="sm" disabled={advance.isPending}
                onClick={() => advance.mutate(slug)}>
          {advance.isPending ? 'Going live…' : 'Go live'}
        </Button>
      </div>
      {startsDispatching && (
        // No link: until the product is live its Automation card is locked.
        <p className="text-sm text-ink-muted">
          This product will start picking up Ready issues. You can change this on the
          product&apos;s Automation card once it&apos;s live.
        </p>
      )}
      {advance.isError && <InlineError error={advance.error} fallback="Could not go live" />}
    </>
  )
}

function ActionButton(
  { action, slug, counts, mapPr }:
  { action: OnboardingAction; slug: string; counts: OnboardingCounts; mapPr: OnboardingMapPr | null },
) {
  const proposeMap = useProposeMap()
  const classify = useClassify()
  switch (action.type) {
    case 'propose_map':
      // The one step that waits on a person with nothing else to prompt them:
      // products sat in `registered` for weeks because the map was assumed to
      // come out of the backlog on its own (#3797). Hence the primary button.
      return (
        <>
          <span className="text-sm text-ink-muted">
            Backlog sync is done. The capability map is not made automatically: start the session
            that drafts it from the backlog.
          </span>
          <Button variant="primary" size="sm" className="self-start" disabled={proposeMap.isPending}
                  onClick={() => proposeMap.mutate(slug)}>
            {proposeMap.isPending ? 'Proposing…' : 'Propose capability map'}
          </Button>
          {proposeMap.isError && (
            <InlineError error={proposeMap.error} fallback="Could not propose the map" />
          )}
        </>
      )
    case 'classify':
      return (
        <>
          <Button variant="secondary" size="sm" className="self-start" disabled={classify.isPending}
                  onClick={() => classify.mutate(slug)}>
            {classify.isPending ? 'Classifying…' : 'Classify backlog'}
          </Button>
          {classify.isError && (
            <InlineError error={classify.error} fallback="Could not start classification" />
          )}
        </>
      )
    case 'await_backfill':
      return <span className="text-sm text-ink-muted">Waiting for backlog sync to finish…</span>
    case 'await_map_pr':
      return <AwaitMapPr slug={slug} mapPr={mapPr} />
    case 'await_triage':
      return <AwaitTriage slug={slug} counts={counts} />
    case 'register':
      return <span className="text-sm text-ink-muted">No repository is attached to this product.</span>
    case 'needs_human':
      return <span className="text-sm text-warning">Needs attention: {action.reason}</span>
    case 'live':
      return null
    default:
      return null
  }
}

// issue #2259 (item 2 of #2165): offered independently of the required
// onboarding ladder above — once the map is merged and the repo's governance
// document has an actual gap (`OnboardingView.offerConstitution`).
function ConstitutionOffer({ slug }: { slug: string }) {
  const propose = useProposeConstitution()
  return (
    <>
      <span className="text-sm text-ink-muted">
        This repository has no ratified constitution yet.
      </span>
      <div className="flex flex-wrap gap-2">
        <Button variant="secondary" size="sm" disabled={propose.isPending}
                onClick={() => propose.mutate(slug)}>
          {propose.isPending ? 'Proposing…' : 'Propose constitution'}
        </Button>
      </div>
      {propose.isError && (
        <InlineError error={propose.error} fallback="Could not propose a constitution" />
      )}
    </>
  )
}

function StepChecklist({ current }: { current: number | null }) {
  return (
    <ol aria-label="Onboarding steps" className="flex flex-col gap-1.5">
      {ONBOARDING_STEPS.map((step, i) => {
        const done = current !== null && i < current
        const isCurrent = i === current
        return (
          <li key={step.action} aria-current={isCurrent ? 'step' : undefined}
              className={cn('flex gap-2 rounded px-2 py-1', isCurrent && 'bg-accent/10')}>
            <span aria-hidden="true" className={cn('w-4 shrink-0 text-center',
              done ? 'text-success' : isCurrent ? 'text-accent' : 'text-ink-muted')}>
              {done ? '✓' : isCurrent ? '●' : '○'}
            </span>
            <span className="flex flex-col">
              <span className={cn('text-sm', isCurrent ? 'font-medium text-ink' : done ? 'text-ink-muted' : 'text-ink')}>
                {step.label}
                {done && <span className="sr-only"> (done)</span>}
                {isCurrent && <span className="sr-only"> (current step)</span>}
              </span>
              <span className="text-xs text-ink-muted">{step.detail}</span>
            </span>
          </li>
        )
      })}
    </ol>
  )
}

export function OnboardingWizard({ slug }: { slug: string }) {
  const { data, isLoading } = useOnboarding(slug)
  if (isLoading || !data) return null
  if (data.state === 'live') {
    if (!data.offerConstitution) return null
    return (
      <div className="mt-2 flex flex-col gap-2 rounded-md border border-edge bg-surface p-3">
        <ConstitutionOffer slug={slug} />
      </div>
    )
  }
  const current = currentStepIndex(data.action, data.state)
  const step = current !== null ? ONBOARDING_STEPS[current] : undefined
  return (
    <section id={ONBOARDING_ANCHOR} aria-labelledby="onboarding-heading"
             className="mt-2 flex flex-col gap-3 rounded-md border border-edge bg-surface p-3">
      <div className="flex flex-col gap-1">
        <h3 id="onboarding-heading" className="font-medium text-ink">
          Onboarding · {onboardingStateLabel(data.state)}
        </h3>
        <span className="text-sm text-ink-muted">
          {data.counts.featureCount} capabilities · {data.counts.openUnclassifiedCount} open items ·{' '}
          {data.counts.pendingProposalCount} awaiting triage
        </span>
      </div>
      <StepChecklist current={current} />
      <div className="flex flex-col gap-2 border-t border-edge pt-3">
        {step && <span className="font-medium text-ink">Next: {step.label}</span>}
        <ActionButton action={data.action} slug={slug} counts={data.counts} mapPr={data.mapPr} />
      </div>
      {data.offerConstitution && <ConstitutionOffer slug={slug} />}
    </section>
  )
}
