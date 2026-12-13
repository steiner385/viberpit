// The product Automation card's job caps (automation-jobs spec §7): the ONLY
// mapping between a product policy key's stored values and the ladder words.
// Nothing here renames a stored value; the card saves the stored value, shows
// the rung. `needs_you_automation` carries no mapping of its own: it is read
// from the `board` job's `needs-you-hygiene` engine, which the server derives
// from `LADDERS`, so a ladder change can never leave this file behind.
import type { Job, Rung } from '@/api/automations'

export type JobCapKey = 'dispatch' | 'session_assistance' | 'needs_you_automation'

export interface JobCap {
  key: JobCapKey
  label: string
  /** The fleet job whose promise explains the cap. */
  jobId: string
}

export const JOB_CAPS: readonly JobCap[] = [
  { key: 'dispatch', label: 'Keep work moving', jobId: 'work' },
  { key: 'session_assistance', label: 'Look after sessions', jobId: 'sessions' },
  { key: 'needs_you_automation', label: 'Keep the board in sync', jobId: 'board' },
]

/** The fourth control keeps its stored values; only its label is the job copy. */
export const RISK_TOLERANCE_LABEL = 'How much may run without you'

/** The fleet jobs shown read-only: a product cannot narrow them. */
export const FLEET_ONLY_JOBS: readonly { id: string; label: string }[] = [
  { id: 'prs', label: 'Land PRs' },
  { id: 'problems', label: 'Report problems' },
]

/** Display word for the session-assistance rung: it follows the fleet's job
 *  dial rather than acting on its own, so "Act" would overpromise. */
const FOLLOW_FLEET = 'Follow fleet'

// Stored value -> rung and the word shown for it, in the stored enum's order —
// the one place a static cap's words live (a rung's word is its own unless
// the cap says otherwise).
const STATIC_WORDS: Record<'dispatch' | 'session_assistance', Record<string, { rung: Rung; word: string }>> = {
  dispatch: {
    off: { rung: 'Off', word: 'Off' }, propose: { rung: 'Suggest', word: 'Suggest' }, auto: { rung: 'Act', word: 'Act' },
  },
  session_assistance: { off: { rung: 'Off', word: 'Off' }, on: { rung: 'Act', word: FOLLOW_FLEET } },
}

/** What the CURRENTLY selected word does, per cap then word: the card's help line
 *  for each cap. A word with no entry falls back to the fleet job's promise. */
const CONSEQUENCES: Record<JobCapKey, Record<string, string>> = {
  dispatch: {
    Off: 'No new issues are picked up for this product.',
    Suggest: 'Ready issues are proposed; you start them.',
    Act: 'Ready issues are picked up and worked automatically.',
  },
  session_assistance: {
    Off: 'Sessions for this product get no automatic answers or nudges.',
    [FOLLOW_FLEET]: "Sessions get the same help as the fleet's Look after sessions job.",
  },
  needs_you_automation: {
    Off: 'Board cards are left as they are.',
    Watch: 'Stale cards are noted for you; nothing is moved.',
    Act: "Stale cards are tidied within this product's risk setting.",
  },
}

/** The consequence line for the selected word, or null for a word it does not know. */
export function consequenceFor(key: JobCapKey, word: string | null): string | null {
  return (word && CONSEQUENCES[key][word]) || null
}

/** stored value -> rung for one cap; null while the served ladder is not loaded. */
export function capRungs(key: JobCapKey, jobs: readonly Job[] | undefined): Record<string, Rung> | null {
  if (key !== 'needs_you_automation') {
    return Object.fromEntries(Object.entries(STATIC_WORDS[key]).map(([v, { rung }]) => [v, rung]))
  }
  const engine = jobs?.find((j) => j.id === 'board')?.engines.find((e) => e.id === 'needs-you-hygiene')
  return engine?.rungs ?? null
}

/** The word shown for a stored value. */
export function wordForValue(key: JobCapKey, value: string, jobs: readonly Job[] | undefined): string | null {
  if (key !== 'needs_you_automation') return STATIC_WORDS[key][value]?.word ?? null
  return capRungs(key, jobs)?.[value] ?? null
}

/** One option per word, in the stored enum's order; a rung two values share
 *  (none today) would list once, under its first value. */
export function capOptions(key: JobCapKey, jobs: readonly Job[] | undefined): { value: string; word: string }[] {
  const rungs = capRungs(key, jobs)
  if (!rungs) return []
  const seen = new Set<string>()
  const out: { value: string; word: string }[] = []
  for (const value of Object.keys(rungs)) {
    const word = wordForValue(key, value, jobs)
    if (word && !seen.has(word)) { seen.add(word); out.push({ value, word }) }
  }
  return out
}
