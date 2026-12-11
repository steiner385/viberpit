// "Use recommended" (automation-jobs spec §8): the button and its confirm.
// The click asks the server for the diff (a dry run) and shows it; nothing is
// written until Apply — one audited event server-side.
import { useRef, useState } from 'react'
import { notify } from '@/shell/notify'
import type { Job, JobChanges } from '@/api/automations'
import { useApplyRecommended } from '@/api/hooks'
import { Button } from '@/ui/Button'
import { ConfirmDialog } from '@/ui/ConfirmDialog'
import { Dialog } from '@/ui/Dialog'
import { changeLine, failureNames, UNDO_LINE } from './jobText'

export interface UseRecommendedDialogProps {
  /** Every job, for the engine names and rung maps the diff is told in. */
  jobs: readonly Job[]
}

export function UseRecommendedDialog({ jobs }: UseRecommendedDialogProps) {
  const apply = useApplyRecommended()
  const [plan, setPlan] = useState<JobChanges['changes'] | null>(null)
  const closeRef = useRef<HTMLButtonElement>(null)
  const engines = jobs.flatMap((j) => j.engines)

  async function preview() {
    try {
      const r = await apply.mutateAsync({ dryRun: true })
      setPlan(r.changes)
    } catch (e) {
      notify.error(`Could not plan the recommended levels: ${(e as Error).message}`)
    }
  }

  async function confirm() {
    try {
      const r = await apply.mutateAsync({})
      if (r.failures.length) notify.error(`Could not change ${failureNames(engines, r.failures)}`)
    } catch (e) {
      notify.error(`Could not apply the recommended levels: ${(e as Error).message}`)
    }
    setPlan(null)
  }

  return (
    <>
      <Button type="button" variant="secondary" size="sm" onClick={() => { void preview() }} disabled={apply.isPending}>
        Use recommended
      </Button>
      <ConfirmDialog
        open={plan !== null && plan.length > 0}
        onClose={() => setPlan(null)}
        onConfirm={confirm}
        tone="warning"
        title="Use the recommended levels?"
        description={plan && (
          <>
            {plan.map((c) => <span key={c.id} className="block">{changeLine(engines, c)}</span>)}
            <span className="mt-1 block">{UNDO_LINE}</span>
          </>
        )}
        confirmLabel="Apply"
      />
      <Dialog
        open={plan !== null && plan.length === 0}
        onClose={() => setPlan(null)}
        title="Use the recommended levels?"
        description="Nothing to change: every engine is already at its recommended level."
        size="sm"
        initialFocus={closeRef}
      >
        <div className="flex justify-end">
          <Button ref={closeRef} type="button" variant="secondary" onClick={() => setPlan(null)}>Close</Button>
        </div>
      </Dialog>
    </>
  )
}
