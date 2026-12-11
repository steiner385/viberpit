// The Jobs view of the Automations scope (automation-jobs spec §10): the six
// job dials in the server's order, the one-time note, and Use recommended.
// The sibling of `AutomationsScopeBody` (the All engines view), on the same
// `ScopeBody` frame and roving tab stop.
import { useMemo } from 'react'
import type { Automation } from '@/api/automations'
import { useJobs } from '@/api/hooks'
import { useRovingRows } from '@/ui/list/useRovingRows'
import { QueryFailureBanner } from '@/ui/QueryFailureBanner'
import { EmptyState } from '@/ui/EmptyState'
import { Skeleton } from '@/ui/Skeleton'
import { ScopeBody } from '@/features/sessions/ScopeBody'
import { JOBS_ID_SCOPE, jobKey } from '../deliveryNavState'
import { JobRow } from './JobRow'
import { JobsFirstVisitNote } from './JobsFirstVisitNote'
import { UseRecommendedDialog } from './UseRecommendedDialog'
import { allAtRecommended, jobStatusText } from './jobText'

export interface JobsScopeBodyProps {
  /** The engine rows the list column already holds, for each job's status text. */
  automations: readonly Automation[]
  selectedKey: string | null
  onOpen: (id: string) => void
}

export function JobsScopeBody({ automations, selectedKey, onOpen }: JobsScopeBodyProps) {
  // The list column owns the poll; the job page reads the same cache entry.
  const query = useJobs({ poll: true })
  const jobs = useMemo(() => query.data ?? [], [query.data])
  const ids = useMemo(() => jobs.map((j) => j.id), [jobs])
  const selectedId = jobs.find((j) => jobKey(j.id) === selectedKey)?.id ?? null
  const { containerRef, rovingKey, onKeyDown } = useRovingRows(ids, selectedId, JOBS_ID_SCOPE)

  return (
    <ScopeBody>
      <JobsFirstVisitNote jobs={jobs} />
      {/* After the note, which says what "on" means; absent when it would change nothing. */}
      {jobs.length > 0 && !allAtRecommended(jobs) && (
        <div><UseRecommendedDialog jobs={jobs} /></div>
      )}
      {query.isError && (
        <QueryFailureBanner message="Could not load jobs." hasData={jobs.length > 0} onRetry={() => { void query.refetch() }} />
      )}
      {query.isLoading && jobs.length === 0 && (
        <div role="status" aria-label="Loading jobs" className="space-y-2">
          {Array.from({ length: 3 }, (_, i) => (
            <div key={i} data-testid="skeleton"><Skeleton lines={2} /></div>
          ))}
        </div>
      )}
      {!query.isLoading && !query.isError && jobs.length === 0 && <EmptyState title="No jobs to show" />}
      {jobs.length > 0 && (
        <div ref={containerRef} role="list" aria-label="Jobs" className="flex flex-col gap-1" onKeyDown={onKeyDown}>
          {jobs.map((j) => (
            <JobRow
              key={j.id}
              job={j}
              statusText={jobStatusText(j, automations)}
              selected={selectedKey === jobKey(j.id)}
              focusable={rovingKey === j.id}
              idScope={JOBS_ID_SCOPE}
              onOpen={onOpen}
            />
          ))}
        </div>
      )}
    </ScopeBody>
  )
}
