// A job's own page (automation-jobs spec §10): the dial, the promise, the
// holding-back line, then every engine the job drives — Recommended beside
// Current, highlighted where they differ (that is what makes the job Custom),
// and `Advanced ›` into the engine's existing `AutomationDetail`. Report problems
// also lists what is waiting across its engines (spec §9.2).
import { Link } from 'react-router-dom'
import type { Automation, Job } from '@/api/automations'
import { cn } from '@/lib/utils'
import { Badge } from '@/ui/Badge'
import { SectionHeading } from '@/ui/SectionHeading'
import { automationFromJobPath } from '../deliveryNavState'
import { ProblemsInbox } from '../automation/FeedbackInbox'
import { JobLevelControl } from './JobLevelControl'
import { customLine, engineMayDoLines, heldBackLine } from './jobText'

export interface JobDetailProps {
  job: Job
  /** For each engine's own status text. */
  automations: readonly Automation[]
}

export function JobDetail({ job, automations }: JobDetailProps) {
  const mayDo = engineMayDoLines(job, automations)
  return (
    <div className="space-y-4">
      <section className="space-y-2" aria-label="Level">
        <div className="flex flex-wrap items-center gap-2">
          <JobLevelControl job={job} size="md" />
          {job.custom.length > 0 && <Badge tone="warning">{customLine(job)}</Badge>}
        </div>
        <p className="text-sm text-ink">{job.promise}</p>
        {job.heldBack.length > 0 && <p className="text-sm text-ink">{heldBackLine(job)}</p>}
        {mayDo.length > 0 && (
          <ul aria-label="What it may do now" className="space-y-0.5 text-sm text-ink-muted">
            {mayDo.map((line) => <li key={line}>{line}</li>)}
          </ul>
        )}
      </section>
      <section className="space-y-2" aria-labelledby="job-engines">
        <SectionHeading id="job-engines">Engines</SectionHeading>
        {/* Scrolls inside its own section on a phone, never the page
            (the `ci/CheckTable` rule). */}
        <div className="overflow-x-auto">
          <table aria-label="Engines" className="w-full text-left text-sm">
            <thead>
              <tr className="text-xs font-medium text-ink-muted">
                <th scope="col" className="px-2 py-1.5">Engine</th>
                <th scope="col" className="px-2 py-1.5">Recommended</th>
                <th scope="col" className="px-2 py-1.5">Current</th>
                <th scope="col" className="px-2 py-1.5">Status</th>
                <th scope="col" className="px-2 py-1.5"><span className="sr-only">Advanced</span></th>
              </tr>
            </thead>
            <tbody>
              {job.engines.map((e) => {
                // The server's rule (`custom`): the stored mode differs from what
                // the job's CURRENT dial would write — the same engines the
                // Custom chip names. A dial turned below the recommendation is
                // not Custom.
                const differs = e.custom
                const status = automations.find((a) => a.id === e.id)?.status.text ?? ''
                return (
                  <tr
                    key={e.id}
                    data-custom={differs ? 'true' : undefined}
                    className={cn('border-t border-edge', differs && 'bg-warning-wash')}
                  >
                    <td className="px-2 py-1.5 text-ink">{e.name}</td>
                    <td className="px-2 py-1.5">{e.recommendedRung}</td>
                    <td className={cn('px-2 py-1.5', differs && 'font-medium')}>
                      {e.rung}
                      {/* Two modes share this rung: equal words, different behaviour. */}
                      {differs && e.rung === e.recommendedRung && (
                        <span className="block text-xs font-normal text-ink">same level, different setting</span>
                      )}
                    </td>
                    <td className="px-2 py-1.5 text-ink-muted">{status}</td>
                    <td className="px-2 py-1.5 text-right">
                      <Link
                        to={automationFromJobPath(e.id, job.id)}
                        className="whitespace-nowrap text-accent hover:underline"
                        aria-label={`Advanced settings for ${e.name}`}
                      >
                        Advanced ›
                      </Link>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      </section>
      {job.id === 'problems' && (
        <section className="space-y-2" aria-labelledby="job-problems">
          <SectionHeading id="job-problems">Needs you</SectionHeading>
          <ProblemsInbox />
        </section>
      )}
    </div>
  )
}
