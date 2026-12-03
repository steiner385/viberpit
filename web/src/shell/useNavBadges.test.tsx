import { describe, it, expect, vi, beforeEach } from 'vitest'
import { renderHook } from '@testing-library/react'
import type { Account, Session } from '@/api/types'
import type { Automation } from '@/api/automations'
import type { TriageProposal } from '@/api/triage'

const useSessions = vi.fn()
const useSessionAttention = vi.fn()
const useAutomations = vi.fn()
const useAccounts = vi.fn()
const useTriage = vi.fn()
const useDecisions = vi.fn()
const useCapacityBinding = vi.fn()

const useDeployState = vi.fn()

vi.mock('@/api/hooks', () => ({
  useSessions: () => useSessions(),
  useSessionAttention: () => useSessionAttention(),
  useAutomations: () => useAutomations(),
  useAccounts: () => useAccounts(),
  useTriage: () => useTriage(),
  useDecisions: (...a: unknown[]) => useDecisions(...a),
  useCapacityBinding: () => useCapacityBinding(),
}))

// Mocked at the DERIVED state, not at the two queries under it: the dot is a
// function of `hasFailure`, and stubbing raw `pending`/`deploy` payloads here
// would make this file a second place that knows how a failure is derived.
vi.mock('@/lib/deployState', () => ({ useDeployState: () => useDeployState() }))

import { useNavBadges, navBadgeProps, type NavBadges } from './useNavBadges'
import { NAV_DEFS, type NavBadgeKey } from './navDefs'

// Typed factories with defaults — real values, not casts. Each fills every
// required field of the real type so a fixture drifting from the real shape
// (a bad status string, a field that belongs to a different type) is a type
// error here, not a silent lie hidden behind `as unknown as T`.

function account(over: Partial<Account> = {}): Account {
  return {
    name: 'acct', status: 'ok', usage: null,
    liveSessions: { active: 0, idle: 0 }, rank: null, rankReason: null,
    ...over,
  }
}

function session(over: Partial<Session> = {}): Session {
  return {
    id: 'a', name: 'a', accountName: 'acct', engine: 'claude_code',
    engineSessionId: null, status: 'idle',
    createdAt: '2024-01-01T00:00:00Z', prs: [],
    ...over,
  }
}

function automation(over: Partial<Automation> = {}): Automation {
  return {
    id: 'a', name: 'a', description: '', enabled: true, mode: null, modes: [],
    status: { text: 'idle', level: 'idle', counts: null },
    configSchema: [], config: {}, lastActiveAt: null, activeSessions: 0,
    ...over,
  }
}

function proposal(over: Partial<TriageProposal> = {}): TriageProposal {
  return {
    proposalKind: 'triage', id: 'p1', workItemId: 'w1', projectSlug: 'kindash', repo: 'steiner385/kindash',
    number: 1, kind: 'issue', title: 't', url: null,
    proposedFeatureId: null, proposedFeatureSlug: null, noFitSuggestion: null,
    reach: null, impact: null, effort: null, confidence: null,
    rationale: null, confidenceLevel: null, status: 'pending', createdAt: null,
    classifiedBy: null, resolvedAt: null,
    ...over,
  }
}

describe('useNavBadges', () => {
  beforeEach(() => {
    useSessions.mockReturnValue({ data: [] })
    // Not loaded yet: the badge falls back to the local count, which the
    // list-based cases below exercise.
    useSessionAttention.mockReturnValue({ data: undefined, dataUpdatedAt: 0 })
    useAutomations.mockReturnValue({ data: [] })
    useAccounts.mockReturnValue({ data: [] })
    useTriage.mockReturnValue({ data: [] })
    useDecisions.mockReturnValue({ data: [] })
    useCapacityBinding.mockReturnValue({ data: undefined })
    useDeployState.mockReturnValue({ hasFailure: false, count: 0 })
  })

  it('every key it returns is a declared NavBadgeKey', () => {
    const { result } = renderHook(() => useNavBadges())
    // Set<string>, not Set<NavBadgeKey>: Object.keys() only ever gives back
    // string, and widening the set (rather than narrowing the key with a
    // cast) is what lets .has() take that string with no assertion at all.
    const badgeKeys = new Set<string>(
      NAV_DEFS.map((d) => d.badge).filter((b): b is NavBadgeKey => b !== undefined),
    )
    for (const key of Object.keys(result.current)) {
      expect(badgeKeys.has(key)).toBe(true)
    }
  })

  it('a zero count comes back as undefined so no badge renders', () => {
    const { result } = renderHook(() => useNavBadges())
    expect(result.current.sessions).toBeUndefined()
    expect(result.current.delivery).toBeUndefined()
    expect(result.current.roadmap).toBeUndefined()
  })

  // 2026-10-01 shell critique, P1: four badge conventions in one pill. The rule
  // is now one — an amber needs-you count, an amber dot, or nothing — and the
  // in-flight PR inventory Pipeline wore ("19") is not a badge at all.
  it('Pipeline has no badge key: the rail never counts inventory', () => {
    expect(NAV_DEFS.find((d) => d.id === 'pipeline')?.badge).toBeUndefined()
    const { result } = renderHook(() => useNavBadges())
    expect(Object.keys(result.current)).not.toContain('pipeline')
  })

  // Finish-line row 3: the Triage section is gone and its queue is the Inbox
  // scope of Roadmap, so the pending count badges Roadmap. The count is the
  // whole app-wide queue (`useTriage()` with no project scope) — the same key
  // the Inbox column reads when it is not narrowed, so nav and scope agree.
  it('roadmap counts pending proposals, and an empty queue shows no badge', () => {
    useTriage.mockReturnValue({ data: [proposal({ id: 'a' }), proposal({ id: 'b' })] })
    const { result } = renderHook(() => useNavBadges())
    // An amber count: the Inbox is a queue, and reads like Sessions' queue.
    expect(result.current.roadmap).toEqual({ count: 2, attention: true })

    useTriage.mockReturnValue({ data: [] })
    const { result: empty } = renderHook(() => useNavBadges())
    expect(empty.current.roadmap).toBeUndefined()
  })

  // The list `useTriage` returns is WIDENED: it also carries the triage loop's
  // fresh auto-accepts for their undo window, so the inbox can render the
  // "auto-accepted · undo" chip. A badge that counted those says "6 need you"
  // about 5 — and the sixth is already decided.
  it('roadmap badge excludes a fresh auto-accept in its undo window', () => {
    useTriage.mockReturnValue({
      data: [
        ...['a', 'b', 'c', 'd', 'e'].map((id) => proposal({ id })),
        proposal({ id: 'auto', status: 'accepted', classifiedBy: 'auto' }),
      ],
    })
    const { result } = renderHook(() => useNavBadges())
    expect(result.current.roadmap).toEqual({ count: 5, attention: true })
  })

  // Spec 2026-09-18 §6: a decision proposal notifies through the EXISTING
  // pending-proposal channel — "no new kind" — so it adds to this badge rather
  // than growing a second one, and it does so through the same
  // `pendingProposals` predicate the classification rows go through.
  it('roadmap counts pending DECISION proposals in the same badge', () => {
    useTriage.mockReturnValue({ data: [proposal({ id: 'a' })] })
    useDecisions.mockReturnValue({
      data: [
        { id: 'd1', status: 'pending' },
        { id: 'd2', status: 'pending' },
        // Already taken: decided work is not backlog, on either list.
        { id: 'd3', status: 'accepted' },
      ],
    })
    const { result } = renderHook(() => useNavBadges())
    expect(result.current.roadmap).toEqual({ count: 3, attention: true })
  })

  it('the badge asks for the bare, impact-free decisions list', () => {
    renderHook(() => useNavBadges())
    expect(useDecisions).toHaveBeenCalledWith()
  })

  it('a decisions-only queue still badges Roadmap', () => {
    useTriage.mockReturnValue({ data: [] })
    useDecisions.mockReturnValue({ data: [{ id: 'd1', status: 'pending' }] })
    const { result } = renderHook(() => useNavBadges())
    expect(result.current.roadmap).toEqual({ count: 1, attention: true })
  })

  it('settings is boolean-or-undefined, never a number', () => {
    useAccounts.mockReturnValue({ data: [account({ status: 'needs-reauth' })] })
    const { result } = renderHook(() => useNavBadges())
    expect(result.current.settings).toBe(true)
    expect(typeof result.current.settings).toBe('boolean')

    useAccounts.mockReturnValue({ data: [] })
    const { result: result2 } = renderHook(() => useNavBadges())
    expect(result2.current.settings).toBeUndefined()
  })

  // Migrated from `DashboardTabs.test.tsx`'s three needs-reauth cases (Task 18),
  // which asserted the amber dot on the Settings TAB. The tab is gone; the rule
  // that decides the dot is here, and `needs-relogin` — a status the case above
  // never exercises — is the half that would silently stop badging.
  it.each([
    ['needs-reauth' as const, true],
    ['needs-relogin' as const, true],
    // #2244: an org-denied account needs an operator's attention just as much
    // as a reauth-needed one, even though reauth itself cannot fix it.
    ['org-denied' as const, true],
    ['ok' as const, undefined],
  ])('an account with status %s gives settings = %s', (status, expected) => {
    useAccounts.mockReturnValue({ data: [account({ status })] })
    const { result } = renderHook(() => useNavBadges())
    expect(result.current.settings).toBe(expected)
  })

  // The deploy banner is hidden on phone (`useAppBanners`, `hideOn: ['phone']`),
  // so a failed deploy would otherwise be completely silent there — Settings ›
  // Deploy holds the detail, but nothing would point at it. This dot is that
  // pointer.
  it('settings lights up when a deploy failed, with no account needing reauth', () => {
    useDeployState.mockReturnValue({ hasFailure: true, count: 0 })
    const { result } = renderHook(() => useNavBadges())
    expect(result.current.settings).toBe(true)
  })

  // Pending commits are routine — master advances all day. Only a FAILURE earns
  // the dot, or Settings would wear one permanently and stop meaning anything.
  it('settings stays clear for commits merely pending deploy', () => {
    useDeployState.mockReturnValue({ hasFailure: false, count: 7 })
    const { result } = renderHook(() => useNavBadges())
    expect(result.current.settings).toBeUndefined()
  })

  it('settings stays boolean when both a reauth and a deploy failure are live', () => {
    useAccounts.mockReturnValue({ data: [account({ status: 'needs-reauth' })] })
    useDeployState.mockReturnValue({ hasFailure: true, count: 3 })
    const { result } = renderHook(() => useNavBadges())
    expect(result.current.settings).toBe(true)
    expect(typeof result.current.settings).toBe('boolean')
  })

  // The Sessions badge is THE QUEUE (PRODUCT.md principle 1; 2026-09-29 critique
  // H1): how many sessions are waiting on a human, in the attention shape so it
  // draws amber. It used to be the Active-scope inventory (DEC-4) — "5 active"
  // on the rail beside "(1) needs you" in the list, two numbers for one question.
  it('sessions counts the needs-you queue, as an attention count', () => {
    useSessions.mockReturnValue({
      data: [
        session({ id: 'a', name: 'a', status: 'idle' }),
        session({ id: 'b', name: 'b', status: 'queued' }),
        session({ id: 'c', name: 'c', status: 'in_progress' }),
        session({ id: 'd', name: 'd', status: 'waiting_input' }),
        session({ id: 'e', name: 'e', status: 'handed_back' }),
        session({ id: 'f', name: 'f', status: 'pending_approval' }),
      ],
    })
    const { result } = renderHook(() => useNavBadges())
    expect(result.current.sessions).toEqual({ count: 3, attention: true })
  })

  it('sessions shows no badge at all when nothing needs you, however many are active', () => {
    useSessions.mockReturnValue({
      data: [
        session({ id: 'a', name: 'a', status: 'idle' }),
        session({ id: 'b', name: 'b', status: 'in_progress' }),
        session({ id: 'c', name: 'c', status: 'waiting_external' }),
        session({ id: 'd', name: 'd', status: 'done' }),
      ],
    })
    const { result } = renderHook(() => useNavBadges())
    expect(result.current.sessions).toBeUndefined()
  })

  it('leaves quiet maintenance sessions out, but counts one that lifted into Active because it needs you', () => {
    // Background exists so these rows do not draw the eye; a maintenance session
    // that needs a human lifts into Active (`backgroundSessions.ts`) and counts.
    useSessions.mockReturnValue({
      data: [
        session({ id: 'a', name: 'a', status: 'idle' }),
        session({ id: 'm1', name: 'pm map', status: 'in_progress', origin: 'pm-onboard', workClass: 'maintenance' }),
        session({ id: 'm2', name: 'pr-doctor fix', status: 'waiting_input', origin: 'pr-doctor', workClass: 'maintenance' }),
      ],
    })
    const { result } = renderHook(() => useNavBadges())
    expect(result.current.sessions).toEqual({ count: 1, attention: true })
  })

  // Plan 4 Task 1A: the badge shows the server's summary — the same endpoint and
  // rule the Android widget reads — but only while it is at least as fresh as the
  // list. A WS frame patches the list in place; the local count (the same rule,
  // fixture-locked to the server's) then answers at once instead of waiting a poll.
  it('a summary fresher than the list wins over the local count', () => {
    useSessions.mockReturnValue({
      data: [session({ id: 'd', status: 'waiting_input' })], dataUpdatedAt: 100,
    })
    useSessionAttention.mockReturnValue({
      data: { needsYou: 4, working: 1, waiting: 0, onlyNeedsYouSessionId: null }, dataUpdatedAt: 200,
    })
    const { result } = renderHook(() => useNavBadges())
    expect(result.current.sessions).toEqual({ count: 4, attention: true })
  })

  it('a summary as fresh as the list wins too, including a zero', () => {
    useSessions.mockReturnValue({
      data: [session({ id: 'd', status: 'waiting_input' })], dataUpdatedAt: 200,
    })
    useSessionAttention.mockReturnValue({
      data: { needsYou: 0, working: 0, waiting: 0, onlyNeedsYouSessionId: null }, dataUpdatedAt: 200,
    })
    const { result } = renderHook(() => useNavBadges())
    expect(result.current.sessions).toBeUndefined()
  })

  it('a list newer than the summary (a WS patch) is counted locally, at once', () => {
    useSessions.mockReturnValue({
      data: [session({ id: 'd', status: 'waiting_input' }), session({ id: 'e', status: 'handed_back' })],
      dataUpdatedAt: 300,
    })
    useSessionAttention.mockReturnValue({
      data: { needsYou: 0, working: 0, waiting: 0, onlyNeedsYouSessionId: null }, dataUpdatedAt: 200,
    })
    const { result } = renderHook(() => useNavBadges())
    expect(result.current.sessions).toEqual({ count: 2, attention: true })
  })

  it('while the summary loads, the local count stands in so the badge never flashes empty', () => {
    useSessions.mockReturnValue({
      data: [session({ id: 'd', status: 'waiting_input' }), session({ id: 'e', status: 'handed_back' })],
      dataUpdatedAt: 100,
    })
    useSessionAttention.mockReturnValue({ data: undefined, dataUpdatedAt: 0 })
    const { result } = renderHook(() => useNavBadges())
    expect(result.current.sessions).toEqual({ count: 2, attention: true })
  })

  it('navBadgeProps renders an attention count as an amber count (count AND attention); there is no bare count', () => {
    const def = NAV_DEFS.find((d) => d.badge === 'sessions')!
    expect(navBadgeProps(def, { sessions: { count: 2, attention: true } } as NavBadges)).toEqual({ count: 2, attention: true })
    expect(navBadgeProps(def, { sessions: true } as NavBadges)).toEqual({ attention: true })
    expect(navBadgeProps(def, { sessions: undefined } as NavBadges)).toEqual({ attention: false })
    // A section with no badge key renders nothing, whatever the badges hold.
    expect(navBadgeProps(NAV_DEFS.find((d) => d.id === 'pipeline')!, { sessions: true } as NavBadges)).toEqual({ attention: false })
  })

  it('delivery is an amber count of the decisions automations are waiting on, independent of live sessions', () => {
    useAutomations.mockReturnValue({ data: [automation({ activeSessions: 3, actionableCount: 2 })] })
    const { result } = renderHook(() => useNavBadges())
    expect(result.current.delivery).toEqual({ count: 2, attention: true })
  })

  // #2936: a disabled Session Feedback's 50 reports were 50 of a 52 badge.
  it('a paused automation\'s parked items neither count nor light the Delivery badge', () => {
    useAutomations.mockReturnValue({ data: [
      automation({ id: 'session-feedback', enabled: false, paused: true, actionableCount: 0, parkedCount: 50 }),
      automation({ id: 'pr-doctor', actionableCount: 2 }),
    ] })
    expect(renderHook(() => useNavBadges()).result.current.delivery).toEqual({ count: 2, attention: true })
    useAutomations.mockReturnValue({ data: [
      automation({ id: 'session-feedback', enabled: false, paused: true, actionableCount: 0, parkedCount: 50 }),
    ] })
    expect(renderHook(() => useNavBadges()).result.current.delivery).toBeUndefined()
  })

  it('a blocked automation (a warn with no typed wait) lights the Delivery dot with nothing to decide', () => {
    useAutomations.mockReturnValue({ data: [automation({ actionableCount: 0, status: { text: 'Reconcile refused', level: 'warn', counts: null } })] })
    const { result } = renderHook(() => useNavBadges())
    expect(result.current.delivery).toBe(true)
    // …but an expected pause (a typed wait) does not.
    useAutomations.mockReturnValue({ data: [automation({ actionableCount: 0, status: { text: 'Paused', level: 'warn', waitingReason: 'schedule', counts: null } })] })
    expect(renderHook(() => useNavBadges()).result.current.delivery).toBeUndefined()
  })

  // spec 2026-09-20 C8: "nothing can run" must be visible from any section.
  it('delivery lights an attention dot when the capacity readout has a binding constraint', () => {
    useCapacityBinding.mockReturnValue({ data: { binding: { layer: 'product', code: 'product_capacity_full', text: 'x' } } })
    const { result } = renderHook(() => useNavBadges())
    expect(result.current.delivery).toBe(true)
  })
  it('a count from actionable automations still wins over the capacity dot', () => {
    useAutomations.mockReturnValue({ data: [automation({ actionableCount: 2 })] })
    useCapacityBinding.mockReturnValue({ data: { binding: { layer: 'product', code: 'product_capacity_full', text: 'x' } } })
    const { result } = renderHook(() => useNavBadges())
    expect(result.current.delivery).toEqual({ count: 2, attention: true })
  })
})

// These three run OUTSIDE the describe block above, so the shared `vi.fn()`
// mocks carry whatever the last describe test left them at (no beforeEach out
// here) — pin useCapacityBinding explicitly so the capacity-binding case above
// doesn't leak an unrelated attention dot into these.
it('unknown automation counts raise attention without inventing a number', () => {
  useAutomations.mockReturnValue({ data: [automation({ activeSessions: 8, actionableCount: null })] })
  useCapacityBinding.mockReturnValue({ data: undefined })
  const { result } = renderHook(() => useNavBadges())
  expect(result.current.delivery).toBe(true)
})

it('disabled services without observations do not create perpetual navigation attention', () => {
  useAutomations.mockReturnValue({ data: [automation({ enabled: false, activeSessions: 0, actionableCount: null, status: { text: 'No observation yet', level: 'unknown', counts: null } })] })
  useCapacityBinding.mockReturnValue({ data: undefined })
  const { result } = renderHook(() => useNavBadges())
  expect(result.current.delivery).toBeUndefined()
})

it('an actual automation error remains attention-worthy with zero actionable items', () => {
  useAutomations.mockReturnValue({ data: [automation({ actionableCount: 0, status: { text: 'Failed', level: 'error', counts: null } })] })
  useCapacityBinding.mockReturnValue({ data: undefined })
  const { result } = renderHook(() => useNavBadges())
  expect(result.current.delivery).toBe(true)
})
