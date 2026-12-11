/**
 * `app.list` for the Delivery section (finish-line spec §4.4). Automations
 * scope: a `Jobs | All engines` segment (automation-jobs spec §10) — the six
 * job dials, or every automation, tier-sorted, with its actionable count.
 * CI health scope: every tracked repo's 7-day check summary. Region-neutral
 * like `RoadmapListColumn`/`SessionListColumn`: it fills whatever
 * `ContextList` gives it and owns no width, no header and no route. Mounted
 * by `shell/listColumns.tsx`, from `useDeliveryWorkspace`'s props.
 */
import { lazy, Suspense } from 'react'
import type { Automation } from '@/api/automations'
import type { CapacityReadout } from '@/api/capacity'
import { AutomationsScopeBody } from './AutomationsScopeBody'
import { CapacityScopeBody } from './capacity/CapacityScopeBody'
import { CiScopeBody } from './CiScopeBody'
import { ciThresholds } from './ci/ciHealth'
import { ScopeSegment } from '@/ui/ScopeSegment'
import { DeliveryScopeSegment } from './DeliveryScopeSegment'
import { automationsViewPath, type AutomationsView, type DeliveryScope } from './deliveryNavState'
import { Skeleton } from '@/ui/Skeleton'

// Lazy: this column mounts in the shell for every section, so a static import
// put the Jobs view's weight on every first paint (bundle budget, initialJs).
const JobsScopeBody = lazy(() => import('./jobs/JobsScopeBody').then((m) => ({ default: m.JobsScopeBody })))

export interface DeliveryListColumnProps {
  scope: DeliveryScope
  /** The Automations scope's view (`automationsView`). */
  view: AutomationsView
  automations: readonly Automation[]
  automationsLoading: boolean
  automationsError: boolean
  repos: readonly string[]
  reposLoading: boolean
  reposError: boolean
  onRetryAutomations?: () => void
  onRetryRepos?: () => void
  capacity: CapacityReadout | undefined
  capacityLoading: boolean
  capacityError: boolean
  /** Key of the open row (`keyForDeliveryItem`), or null. */
  selectedKey: string | null
  onOpenAutomation: (id: string) => void
  onOpenJob: (id: string) => void
  onOpenRepo: (repo: string) => void
}

export function DeliveryListColumn({
  scope, view, automations, automationsLoading, automationsError,
  repos, reposLoading, reposError, onRetryAutomations, onRetryRepos,
  capacity, capacityLoading, capacityError,
  selectedKey, onOpenAutomation, onOpenJob, onOpenRepo,
}: DeliveryListColumnProps) {
  return (
    <div className="flex h-full min-h-0 flex-col overflow-hidden">
      <div className="shrink-0 p-2">
        <DeliveryScopeSegment
          scope={scope}
          automationCount={automations.length}
          ciCount={repos.length}
          capacityCount={capacity?.binding ? 1 : 0}
        />
        {/* A visible segment, never a hidden toggle: the full engine list
            stays one click away (spec §10, anti-goal 3). */}
        {scope === 'automations' && (
          <ScopeSegment
            label="Automations view"
            className="mt-1"
            items={[
              { to: automationsViewPath('jobs'), label: 'Jobs', current: view === 'jobs' },
              { to: automationsViewPath('engines'), label: 'All engines', current: view === 'engines' },
            ]}
          />
        )}
      </div>
      {scope === 'automations' && view === 'jobs' && (
        <Suspense fallback={<div role="status" aria-label="Loading jobs" className="p-2"><Skeleton lines={2} /></div>}>
          <JobsScopeBody automations={automations} selectedKey={selectedKey} onOpen={onOpenJob} />
        </Suspense>
      )}
      {scope === 'automations' && view === 'engines' && (
        <AutomationsScopeBody
          automations={automations}
          isLoading={automationsLoading}
          isError={automationsError}
          onRetry={onRetryAutomations}
          selectedKey={selectedKey}
          onOpen={onOpenAutomation}
        />
      )}
      {scope === 'ci' && (
        <CiScopeBody
          repos={repos}
          isLoading={reposLoading}
          isError={reposError}
          onRetry={onRetryRepos}
          // The CI/CD Doctor's thresholds come off the automations list this
          // column already holds — no second fetch for a verdict.
          thresholds={ciThresholds(automations)}
          selectedKey={selectedKey}
          onOpen={onOpenRepo}
        />
      )}
      {scope === 'capacity' && (
        <CapacityScopeBody
          capacity={capacity}
          isLoading={capacityLoading}
          isError={capacityError}
        />
      )}
    </div>
  )
}
