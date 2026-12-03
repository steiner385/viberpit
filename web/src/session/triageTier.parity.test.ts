// @vitest-environment node
// The web half of the needs-you parity lock. `triage-parity.json` is shared with
// `server/tests/test_triage_parity.py`, which runs the same cases through
// `server/sessions/triage.py` — the rule behind GET /api/sessions/attention, which the
// Sessions badge and the Android widget read. A change to either copy of the rule
// that the other lacks turns one of the two tests red.
import { describe, it, expect } from 'vitest'
import type { Session } from '@/api/types'
import fixture from './triage-parity.json'
import { needsYouCount, triageTier } from './triageTier'
import { isBackgroundSession } from './backgroundSessions'

interface ParityCase {
  name: string
  session: Record<string, unknown>
  tier: string
  needsYou: boolean
  background: boolean
}

const cases = fixture.cases as ParityCase[]
const asSession = (c: ParityCase) => ({ name: c.name, ...c.session }) as unknown as Session

describe('triage parity fixture', () => {
  it('has cases', () => {
    expect(cases.length).toBeGreaterThan(40)
  })

  it.each(cases.map((c) => [c.name, c] as const))('%s', (_name, c) => {
    const s = asSession(c)
    expect(triageTier(s)).toBe(c.tier)
    expect(isBackgroundSession(s)).toBe(c.background)
    expect(needsYouCount([s].filter((x) => !isBackgroundSession(x)))).toBe(c.needsYou ? 1 : 0)
  })

  it("the badge's count over the foreground cases equals the server-computed count", () => {
    const all = cases.map(asSession)
    expect(needsYouCount(all.filter((s) => !isBackgroundSession(s))))
      .toBe(fixture.expectedCounts.needsYou)
  })
})
