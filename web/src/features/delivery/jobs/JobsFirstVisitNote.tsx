// The one-time note over the Jobs list (automation-jobs spec §8): what "on"
// means, said once, then gone for good once dismissed.
import type { Job } from '@/api/automations'
import { Banner } from '@/ui/Banner'
import { useJobsFirstVisitDismissed } from './jobsFirstVisit'
import { actingNowLine } from './jobText'

export interface JobsFirstVisitNoteProps {
  jobs: readonly Job[]
}

export function JobsFirstVisitNote({ jobs }: JobsFirstVisitNoteProps) {
  const [dismissed, dismiss] = useJobsFirstVisitDismissed()
  // "These jobs are on" is false while no job is: say nothing rather than lie.
  if (dismissed || !jobs.some((j) => j.rung !== 'Off')) return null
  const now = actingNowLine(jobs)
  return (
    <Banner tone="info" onDismiss={dismiss}
      title={'These jobs are on. Act means ViberPit does routine work inside your gates; '
        + 'anything that changes direction waits for you. Turn any job down here.'}>
      {now && <span className="block">{now}</span>}
    </Banner>
  )
}
