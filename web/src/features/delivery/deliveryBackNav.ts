/**
 * Where an open Delivery item's Back link goes. Split from `deliveryNavState`
 * because the shell (nav, routes, open items, the list column) imports that
 * module, so everything in it ships on the initial path (`web/bundle-budget.json`,
 * #3771); Back links matter only once `DeliveryPage` has loaded, and only it and
 * the job detail import this. The paths themselves are still spelled in
 * `deliveryNavState`.
 */
import {
  automationPath, automationsView, automationsViewPath, deliveryPath, jobPath, type DeliveryScope,
} from './deliveryNavState'

/** Where an open item's Back link goes: its scope's list, and for Automations the
 *  view the list column shows beside the item (`automationsView`) — so an engine
 *  opened from All engines goes back to All engines, a job back to Jobs. */
export function deliveryBackPath(scope: DeliveryScope, pathname: string, search: string): string {
  // An engine opened through a job's "Advanced ›" (`?from=<job>`) goes back to that job.
  const from = new URLSearchParams(search).get('from')
  if (from) return jobPath(from)
  return scope === 'automations' ? automationsViewPath(automationsView(pathname, search)) : deliveryPath(scope)
}
/** An engine's page, opened from job `jobId`'s Advanced link: Back returns to that job. */
export const automationFromJobPath = (id: string, jobId: string) =>
  `${automationPath(id)}?from=${encodeURIComponent(jobId)}`
