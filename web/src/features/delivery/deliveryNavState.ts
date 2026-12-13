/**
 * Where the Delivery section lives and what is open — the one module that
 * spells these paths (finish-line spec §4.2), modelled on
 * `features/roadmap/roadmapNavState.ts`. The route PARAM NAMES are the contract:
 * the open-item resolver discriminates on them alone (`automationId`,
 * `owner` + `repo`, `capacityPane`), never on `id`, so a Delivery route can
 * never be mistaken for a live session.
 */
export const DELIVERY_PATH = '/delivery'
export const AUTOMATION_ROUTE = `${DELIVERY_PATH}/automations/:automationId`
export const CI_REPO_ROUTE = `${DELIVERY_PATH}/ci/:owner/:repo`
/**
 * The Capacity pane as an OPEN ITEM, so a phone or tablet can show it.
 *
 * Capacity used to be the one scope with no route of its own: on desktop the
 * pane sat beside the list, but below desktop the shell gives the single band
 * to the list (`app.list` in `AppShell`'s matrix) whenever nothing is open, so
 * the push-level radios, the runner ceiling and the products table were
 * unreachable — and the stack's own "Runner ceiling" / "Products" links were
 * hash anchors into that hidden pane (2026-10-01 Delivery re-critique, P0).
 * The resolver discriminates on param NAMES, so the pane carries one:
 * `capacityPane`, whose only value is the governor's controls.
 */
export const CAPACITY_PANE = 'governor'
export const CAPACITY_ROUTE = `${DELIVERY_PATH}/capacity/:capacityPane`

export type DeliveryScope = 'automations' | 'ci' | 'capacity'
export const DELIVERY_SCOPES: readonly DeliveryScope[] = ['automations', 'ci', 'capacity']

export function deliveryScopeForSearch(search: string): DeliveryScope {
  const v = new URLSearchParams(search).get('scope')
  return (DELIVERY_SCOPES as readonly string[]).includes(v ?? '') ? (v as DeliveryScope) : 'automations'
}

/** The scope the list should show: a detail path names its own scope; on the
 *  bare section path `?scope=` decides. */
export function deliveryScope(pathname: string, search: string): DeliveryScope {
  if (pathname.startsWith(`${DELIVERY_PATH}/ci/`)) return 'ci'
  if (pathname.startsWith(`${DELIVERY_PATH}/automations/`)) return 'automations'
  if (pathname.startsWith(`${DELIVERY_PATH}/capacity/`)) return 'capacity'
  return deliveryScopeForSearch(search)
}

export function deliveryPath(scope: DeliveryScope = 'automations'): string {
  return scope === 'automations' ? DELIVERY_PATH : `${DELIVERY_PATH}?scope=${scope}`
}
export const automationPath = (id: string) => `${DELIVERY_PATH}/automations/${encodeURIComponent(id)}`
/** `repo` is `owner/name`; each half is one path segment. */
export const ciRepoPath = (repo: string) => {
  const [owner, name] = repo.split('/')
  return `${DELIVERY_PATH}/ci/${encodeURIComponent(owner ?? '')}/${encodeURIComponent(name ?? '')}`
}
/** The Capacity pane, open as an item; `hash` names a section inside it
 *  (`runner`, `products`) the way the stack's anchors always have. */
export const capacityPath = (hash?: string) =>
  `${DELIVERY_PATH}/capacity/${CAPACITY_PANE}${hash ? `#${hash}` : ''}`

/**
 * The Automations scope's two views (automation-jobs spec §10): the six job
 * dials, or every engine as today's list. A visible segment, so the full list
 * stays one click away; `?view=` so a link carries it.
 */
export type AutomationsView = 'jobs' | 'engines'
const AUTOMATIONS_VIEWS: readonly AutomationsView[] = ['jobs', 'engines']

/** Jobs by default; an engine's own page belongs to the full list, where its
 *  row is the highlighted one, unless the address names a view. */
export function automationsView(pathname: string, search: string): AutomationsView {
  const v = new URLSearchParams(search).get('view')
  if ((AUTOMATIONS_VIEWS as readonly string[]).includes(v ?? '')) return v as AutomationsView
  return pathname.startsWith(`${DELIVERY_PATH}/automations/`) ? 'engines' : 'jobs'
}
export const automationsViewPath = (view: AutomationsView) =>
  view === 'jobs' ? DELIVERY_PATH : `${DELIVERY_PATH}?view=engines`
/** Where an open item's Back link goes: its scope's list, and for Automations the
 *  view the list column shows beside the item (`automationsView`) — so an engine
 *  opened from All engines goes back to All engines, a job back to Jobs. */
export function deliveryBackPath(scope: DeliveryScope, pathname: string, search: string): string {
  // An engine opened through a job's "Advanced ›" (`?from=<job>`) goes back to that job.
  const from = pathname.startsWith(`${DELIVERY_PATH}/automations/`) ? new URLSearchParams(search).get('from') : null
  if (from) return jobPath(from)
  return scope === 'automations' ? automationsViewPath(automationsView(pathname, search)) : deliveryPath(scope)
}
/** An engine's page, opened from job `jobId`'s Advanced link: Back returns to that job. */
export const automationFromJobPath = (id: string, jobId: string) =>
  `${automationPath(id)}?from=${encodeURIComponent(jobId)}`
/** A job opens from the search (`?job=`), the way Roadmap's inbox proposal
 *  does: a job is not an engine, so it takes no `automationId`-shaped route. */
export const jobPath = (id: string) => `${DELIVERY_PATH}?job=${encodeURIComponent(id)}`

export type DeliveryOpenItem =
  | { kind: 'automation'; automationId: string }
  | { kind: 'ciRepo'; repo: string }
  | { kind: 'capacity' }
  | { kind: 'job'; jobId: string }

/** Route params decide first, by PARAM NAME; only the bare section path reads
 *  `?job=`, and only on the Automations scope. `search` is optional so a
 *  params-only caller still compiles. */
export function deliveryOpenItem(
  params: Readonly<Record<string, string | undefined>>,
  search?: URLSearchParams,
): DeliveryOpenItem | null {
  const { automationId, owner, repo, capacityPane } = params
  if (automationId) return { kind: 'automation', automationId }
  if (owner && repo) return { kind: 'ciRepo', repo: `${owner}/${repo}` }
  // An unknown pane name is not an item (the same rule `DrawerHost` applies to
  // `?drawer=`): the page falls back to the scope, never to an empty pane.
  if (capacityPane === CAPACITY_PANE) return { kind: 'capacity' }
  const job = search?.get('job')
  if (job && (search?.get('scope') ?? 'automations') === 'automations') return { kind: 'job', jobId: job }
  return null
}

export const automationKey = (id: string) => `automation:${id}`
export const ciRepoKey = (repo: string) => `ci:${repo}`
export const jobKey = (id: string) => `job:${id}`
/** The Capacity scope has no rows to highlight; the key exists so the open
 *  item is still keyed like the others. */
export const CAPACITY_KEY = 'capacity'

/** `CardFrame` id namespaces for the list column's row lists, the ones
 *  `ui/list/useRovingRows` looks rows up under. Named here, beside the keys,
 *  because two parties must agree on each: the scope body that owns the list
 *  and the row that mints the id (the roadmap's `TREE_ID_SCOPE` precedent). */
export const AUTOMATIONS_ID_SCOPE = 'delivery-automations'
export const CI_ID_SCOPE = 'delivery-ci'
export const JOBS_ID_SCOPE = 'delivery-jobs'

/** The list-row key an open item highlights. */
export function keyForDeliveryItem(item: DeliveryOpenItem | null): string | null {
  if (!item) return null
  if (item.kind === 'automation') return automationKey(item.automationId)
  if (item.kind === 'ciRepo') return ciRepoKey(item.repo)
  if (item.kind === 'job') return jobKey(item.jobId)
  return CAPACITY_KEY
}
