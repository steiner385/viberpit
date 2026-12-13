// The words a job surface shows, in one place: rung labels and engine NAMES
// only — never an engine id or a mode id (automation-jobs spec §10).
import type { Automation, Job, JobChanges, JobEngine } from '@/api/automations'

type Change = JobChanges['changes'][number]

/** "PR doctor: Act → Suggest". The write payload speaks mode ids; they are
 *  translated through the engine's own rung map. The BEFORE side is the
 *  engine's current rung when the stored mode is unchanged, because a disabled
 *  engine reads Off whatever mode it stores. */
export function changeLine(engines: readonly JobEngine[], c: Change): string {
  const e = engines.find((x) => x.id === c.id)
  if (!e) return 'An engine changes level'
  const before = c.before === e.mode ? e.rung : e.rungs[c.before] ?? e.rung
  const after = e.rungs[c.after] ?? 'another level'
  // Two modes can share a rung: "Watch → Watch" would show a no-op while the
  // engine starts doing something else (the anti-lie rule, spec §3).
  if (before === after) {
    return c.after === e.recommendedMode
      ? `${e.name}: stays ${after}, switches to its recommended setting`
      : `${e.name}: stays ${after}, changes how it works at that level`
  }
  return `${e.name}: ${before} → ${after}`
}

/** Every engine names this write failed on, for the error toast. */
export function failureNames(engines: readonly JobEngine[], failures: JobChanges['failures']): string {
  return failures.map((f) => engines.find((e) => e.id === f.id)?.name ?? 'an engine').join(', ')
}

/** The row's status: how many items need you, then what its running engines say about themselves, deduped
 *  (three engines all "Idle" read once). Off engines say nothing. */
export function jobStatusText(job: Job, automations: readonly Automation[]): string {
  const texts: string[] = []
  for (const e of job.engines) {
    if (e.rung === 'Off') continue
    const a = automations.find((x) => x.id === e.id)
    const t = a && a.status.level !== 'unknown' ? a.status.text.trim() : ''
    if (t && !texts.includes(t)) texts.push(t)
  }
  const engines = texts.length ? texts.join(' · ') : job.rung === 'Off' ? 'Off' : ''
  const needs = (job.needsYou ?? 0) > 0 ? `${job.needsYou} ${job.needsYou === 1 ? 'needs' : 'need'} you` : ''
  return [needs, engines].filter(Boolean).join(' · ')
}

/** What each running engine does at its CURRENT setting, in the engine's own words
 *  (its oversight `modeDescriptions`, the one source for what a mode may do) —
 *  never composed here, so the line cannot promise more than the engine says.
 *  Off engines and engines with no description say nothing. */
export function engineMayDoLines(job: Pick<Job, 'engines'>, automations: readonly Automation[]): string[] {
  const lines: string[] = []
  for (const e of job.engines) {
    if (e.rung === 'Off') continue
    const text = automations.find((a) => a.id === e.id)?.oversight?.modeDescriptions[e.mode]?.trim()
    if (text) lines.push(`${e.name}: ${text}`)
  }
  return lines
}

export const NO_ACTIONS_YET = 'no actions yet'
export const UNDO_LINE = 'You can set this back here at any time.'

export const heldBackLine = (job: Pick<Job, 'heldBack'>) => `Held back: ${job.heldBack.join('; ')}`

export function customLine(job: Pick<Job, 'custom' | 'engines'>): string {
  const names = job.custom.map((id) => job.engines.find((e) => e.id === id)?.name).filter(Boolean)
  return `Custom: ${names.join(', ')}`
}

/** Whether every engine already runs at its recommendation — mode and rung, so a
 *  disabled engine (rung Off) holding its recommended mode still counts as off it.
 *  "Use recommended" would change nothing then, so it is not offered. */
export function allAtRecommended(jobs: readonly Pick<Job, 'engines'>[]): boolean {
  return jobs.every((j) => j.engines.every((e) => e.mode === e.recommendedMode && e.rung === e.recommendedRung))
}

const engineOf = (jobs: readonly Job[], jobId: string, engineId: string) =>
  jobs.find((j) => j.id === jobId)?.engines.find((e) => e.id === engineId)

/** What the jobs do on their own right now, each clause only while it is true
 *  (spec §3 anti-lie): issues get picked up only while the runner acts and some
 *  product dispatches without asking; red PRs get repaired only while PR Doctor
 *  repairs on its own; stuck sessions get nudged only while Autopilot acts on its
 *  own. `null` when none holds. */
export function actingNowLine(jobs: readonly Job[]): string | null {
  const work = jobs.find((j) => j.id === 'work')
  const clauses = [
    engineOf(jobs, 'work', 'backlog-runner')?.rung === 'Act' && (work?.autoDispatchProducts ?? 0) > 0
      && 'issues get picked up',
    engineOf(jobs, 'prs', 'pr-doctor')?.mode === 'auto' && 'red PRs get repaired',
    engineOf(jobs, 'sessions', 'autopilot')?.mode === 'auto' && 'stuck sessions get nudged',
  ].filter((c): c is string => Boolean(c))
  if (clauses.length === 0) return null
  const list = clauses.length < 3
    ? clauses.join(' and ')
    : `${clauses.slice(0, -1).join(', ')}, and ${clauses[clauses.length - 1]}`
  return `Right now that means: ${list}.`
}
