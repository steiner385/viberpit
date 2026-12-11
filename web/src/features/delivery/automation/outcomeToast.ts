import { notify } from '@/shell/notify'

/** The toast for a TriggerResult-shaped outcome: one level → tone mapping for
 *  every automation action (card buttons and the clustered inbox alike). */
export function outcomeToast(r: { level: string; message: string }) {
  if (r.level === 'ok') notify.success(r.message)
  else if (r.level === 'warn') notify.warning(r.message, { pill: true })
  else notify.error(r.message)
}
