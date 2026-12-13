// @vitest-environment node
import { describe, it, expect } from 'vitest'
import {
  AUTOMATION_ROUTE, CAPACITY_KEY, CAPACITY_ROUTE, CI_REPO_ROUTE, DELIVERY_PATH, automationKey, automationPath,
  automationsView, automationsViewPath, capacityPath, ciRepoKey, ciRepoPath, jobKey, jobPath,
  deliveryOpenItem, deliveryPath, deliveryScope, deliveryScopeForSearch, keyForDeliveryItem,
} from './deliveryNavState'
import { deliveryBackPath } from './deliveryBackNav'

describe('deliveryNavState', () => {
  it('spells the paths once', () => {
    expect(DELIVERY_PATH).toBe('/delivery')
    expect(AUTOMATION_ROUTE).toBe('/delivery/automations/:automationId')
    expect(CI_REPO_ROUTE).toBe('/delivery/ci/:owner/:repo')
    expect(deliveryPath()).toBe('/delivery')
    expect(deliveryPath('automations')).toBe('/delivery')
    expect(deliveryPath('ci')).toBe('/delivery?scope=ci')
    expect(deliveryPath('capacity')).toBe('/delivery?scope=capacity')
    expect(automationPath('pr-doctor')).toBe('/delivery/automations/pr-doctor')
    expect(ciRepoPath('cairnea/KinDash')).toBe('/delivery/ci/cairnea/KinDash')
    // 2026-10-01 Delivery re-critique, P0: the Capacity pane as an item, so a
    // phone can open it; a hash names a section inside it.
    expect(CAPACITY_ROUTE).toBe('/delivery/capacity/:capacityPane')
    expect(capacityPath()).toBe('/delivery/capacity/governor')
    expect(capacityPath('runner')).toBe('/delivery/capacity/governor#runner')
  })
  it('reads the scope from ?scope=, defaulting to automations', () => {
    expect(deliveryScopeForSearch('')).toBe('automations')
    expect(deliveryScopeForSearch('?scope=ci')).toBe('ci')
    expect(deliveryScopeForSearch('?scope=capacity')).toBe('capacity')
    expect(deliveryScopeForSearch('?scope=nope')).toBe('automations')
  })
  it('a detail path implies its scope, whatever the search says', () => {
    expect(deliveryScope('/delivery/ci/o/r', '')).toBe('ci')
    expect(deliveryScope('/delivery/automations/pr-doctor', '?scope=ci')).toBe('automations')
    expect(deliveryScope('/delivery', '?scope=ci')).toBe('ci')
    expect(deliveryScope('/delivery', '?scope=capacity')).toBe('capacity')
    expect(deliveryScope('/delivery/capacity/governor', '?scope=ci')).toBe('capacity')
  })
  it('resolves the open item by PARAM NAME only', () => {
    expect(deliveryOpenItem({ automationId: 'pr-doctor' })).toEqual({ kind: 'automation', automationId: 'pr-doctor' })
    expect(deliveryOpenItem({ owner: 'o', repo: 'r' })).toEqual({ kind: 'ciRepo', repo: 'o/r' })
    expect(deliveryOpenItem({ capacityPane: 'governor' })).toEqual({ kind: 'capacity' })
    // An unknown pane is not an item (the `?drawer=bogus` rule): the page falls
    // back to the scope rather than opening an empty pane.
    expect(deliveryOpenItem({ capacityPane: 'bogus' })).toBeNull()
    expect(deliveryOpenItem({ id: 'x' })).toBeNull()
    expect(deliveryOpenItem({})).toBeNull()
  })
  it('keys rows the way the open item is keyed', () => {
    expect(keyForDeliveryItem({ kind: 'automation', automationId: 'a' })).toBe(automationKey('a'))
    expect(keyForDeliveryItem({ kind: 'ciRepo', repo: 'o/r' })).toBe(ciRepoKey('o/r'))
    expect(keyForDeliveryItem({ kind: 'capacity' })).toBe(CAPACITY_KEY)
    expect(keyForDeliveryItem(null)).toBeNull()
  })
  it('Jobs | All engines: the segment is URL state, Jobs by default', () => {
    expect(automationsViewPath('jobs')).toBe('/delivery')
    expect(automationsViewPath('engines')).toBe('/delivery?view=engines')
    expect(automationsView('/delivery', '')).toBe('jobs')
    expect(automationsView('/delivery', '?view=engines')).toBe('engines')
    expect(automationsView('/delivery', '?view=bogus')).toBe('jobs')
    // An engine's own page belongs to the full list, where its row is highlighted.
    expect(automationsView('/delivery/automations/pr-doctor', '')).toBe('engines')
  })
  it('Back from an open item returns to the list view it was opened from', () => {
    // An engine (opened from All engines) goes back to All engines, not Jobs.
    expect(deliveryBackPath('automations', '/delivery/automations/pr-doctor', '')).toBe('/delivery?view=engines')
    // A job goes back to Jobs; an explicit view in the address wins.
    expect(deliveryBackPath('automations', '/delivery', '?job=prs')).toBe('/delivery')
    expect(deliveryBackPath('automations', '/delivery', '?job=prs&view=engines')).toBe('/delivery?view=engines')
    // An engine opened through a job's Advanced link goes back to that job.
    expect(deliveryBackPath('automations', '/delivery/automations/pr-doctor', '?from=prs')).toBe('/delivery?job=prs')
    expect(deliveryBackPath('ci', '/delivery/ci/o/r', '')).toBe('/delivery?scope=ci')
    expect(automationsView('/delivery/automations/pr-doctor', '?view=jobs')).toBe('jobs')
  })
  it('a job opens from ?job= on the automations scope only', () => {
    expect(jobPath('prs')).toBe('/delivery?job=prs')
    expect(deliveryOpenItem({}, new URLSearchParams('job=prs'))).toEqual({ kind: 'job', jobId: 'prs' })
    expect(deliveryOpenItem({}, new URLSearchParams('scope=ci&job=prs'))).toBeNull()
    // A route param still wins over the search.
    expect(deliveryOpenItem({ automationId: 'pr-doctor' }, new URLSearchParams('job=prs')))
      .toEqual({ kind: 'automation', automationId: 'pr-doctor' })
    expect(keyForDeliveryItem({ kind: 'job', jobId: 'prs' })).toBe(jobKey('prs'))
  })
})
