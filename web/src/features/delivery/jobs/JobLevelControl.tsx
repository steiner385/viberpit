// A job's dial: a `Select` of the rungs the job offers, and a confirm that
// lists what moving it would write before anything is written (spec §5.2 —
// moving a dial writes engine modes). Shared by the list row and the detail.
import { useState } from 'react'
import { notify } from '@/shell/notify'
import type { Job, JobChanges, Rung } from '@/api/automations'
import { useSetJobLevel } from '@/api/hooks'
import { ConfirmDialog } from '@/ui/ConfirmDialog'
import { Select } from '@/ui/Select'
import { changeLine, failureNames, UNDO_LINE } from './jobText'

export interface JobLevelControlProps {
  job: Job
  size?: 'sm' | 'md'
  /** Sizing for the select, e.g. the list row's fixed narrow width. */
  className?: string
}

export function JobLevelControl({ job, size = 'sm', className }: JobLevelControlProps) {
  const setLevel = useSetJobLevel()
  const [plan, setPlan] = useState<{ level: Rung; changes: JobChanges['changes'] } | null>(null)

  async function preview(level: Rung) {
    if (level === job.rung) return
    try {
      const r = await setLevel.mutateAsync({ jobId: job.id, level, dryRun: true })
      setPlan({ level, changes: r.changes })
    } catch (e) {
      notify.error(`Could not plan ${job.label}: ${(e as Error).message}`)
    }
  }

  async function apply() {
    if (!plan) return
    // An empty diff has nothing to write; the confirm just closes.
    if (plan.changes.length === 0) { setPlan(null); return }
    try {
      const r = await setLevel.mutateAsync({ jobId: job.id, level: plan.level })
      if (r.failures.length) notify.error(`${job.label}: could not change ${failureNames(job.engines, r.failures)}`)
    } catch (e) {
      notify.error(`Could not set ${job.label}: ${(e as Error).message}`)
    }
    setPlan(null)
  }

  return (
    <>
      {/* The row opens on a click anywhere a button or link is not; a select is
          neither, so its click is kept to itself. */}
      <span onClick={(e) => e.stopPropagation()} className="contents">
        <Select
          aria-label={`${job.label} level`}
          size={size}
          className={className}
          value={plan?.level ?? job.rung}
          disabled={setLevel.isPending}
          onChange={(e) => { void preview(e.target.value as Rung) }}
        >
          {job.available.map((r) => <option key={r} value={r}>{r}</option>)}
        </Select>
      </span>
      <ConfirmDialog
        open={plan !== null}
        onClose={() => setPlan(null)}
        onConfirm={apply}
        tone="warning"
        title={`Set ${job.label} to ${plan?.level ?? ''}?`}
        description={plan && plan.changes.length > 0
          ? (
            <>
              {plan.changes.map((c) => <span key={c.id} className="block">{changeLine(job.engines, c)}</span>)}
              <span className="mt-1 block">{UNDO_LINE}</span>
            </>
          )
          : 'Nothing to change.'}
        confirmLabel={plan && plan.changes.length === 0 ? 'OK' : `Set to ${plan?.level ?? ''}`}
      />
    </>
  )
}
