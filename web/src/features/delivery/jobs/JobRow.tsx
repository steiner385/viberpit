// One job in the Jobs view (automation-jobs spec §10): the label, its dial,
// what its engines say, then — each on its own line — what the dial holds back,
// which engines are Custom, and the last thing it did. Built on `CardFrame`
// like `rows/AutomationRow`, so the list keeps the one roving tab stop.
import { Link } from 'react-router-dom'
import type { Job } from '@/api/automations'
import { CardFrame } from '@/ui/list/CardFrame'
import { Badge } from '@/ui/Badge'
import { TIER_ACCENT } from '@/features/roadmap/roadmapTier'
import { useNow } from '@/hooks/useNow'
import { isValidTimestamp, relTime } from '@/lib/relativeTime'
import { automationPath, jobKey } from '../deliveryNavState'
import { JobLevelControl } from './JobLevelControl'
import { customLine, heldBackLine, NO_ACTIONS_YET } from './jobText'

export interface JobRowProps {
  job: Job
  /** The engines' own status text (`jobStatusText`). */
  statusText: string
  selected: boolean
  focusable?: boolean
  idScope?: string
  onOpen: (id: string) => void
}

export function JobRow({ job, statusText, selected, focusable, idScope, onOpen }: JobRowProps) {
  const last = job.lastAction
  const hasLast = last !== null && isValidTimestamp(last.at)
  const now = useNow(60_000, hasLast)
  return (
    <div data-testid={`row-${jobKey(job.id)}`} data-row-key={job.id} role="listitem" aria-current={selected ? 'true' : undefined}>
      <CardFrame
        id={job.id}
        idScope={idScope}
        openLabel={`Open job ${job.label}`}
        railClass={(job.needsYou ?? 0) > 0 ? TIER_ACCENT['needs-you'].rail : job.rung === 'Off' ? TIER_ACCENT.idle.rail : TIER_ACCENT.live.rail}
        selected={selected}
        focusable={focusable}
        listMode={false}
        swipeEnabled={false}
        onOpen={onOpen}
        identity={<span className="truncate text-sm font-medium text-ink">{job.label}</span>}
        // A fixed narrow dial: a full-width select squeezed the job's name out of
        // the row entirely, at phone width and in the desktop list column alike.
        trailing={<JobLevelControl job={job} className="w-24 shrink-0" />}
      >
        {statusText && <span className="block truncate text-xs text-ink-muted" title={statusText}>{statusText}</span>}
        {/* The anti-lie line (spec §3, §10): its own line, body contrast. */}
        {job.heldBack.length > 0 && <p className="text-xs text-ink">{heldBackLine(job)}</p>}
        {(job.custom.length > 0 || hasLast || job.lastAction === null) && (
          <div className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-ink-muted">
            {job.custom.length > 0 && <Badge tone="warning">{customLine(job)}</Badge>}
            {hasLast && last && (
              // The event itself lives on its engine's Events tab.
              <Link to={`${automationPath(last.automationId)}?tab=events`} className="min-w-0 truncate hover:underline" title={last.at}>
                last: {last.text} {relTime(last.at, now || undefined)}
              </Link>
            )}
            {job.lastAction === null && <span>{NO_ACTIONS_YET}</span>}
          </div>
        )}
      </CardFrame>
    </div>
  )
}
