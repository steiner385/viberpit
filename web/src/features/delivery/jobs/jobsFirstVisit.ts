// Whether the one-time Jobs note (spec §8) has been dismissed — one store,
// persisted, shared by every mounted copy of the note.
import { useSyncExternalStore } from 'react'
import { storageKey } from '@/lib/storageKey'

export const JOBS_FIRST_VISIT_KEY = storageKey('jobs.firstVisitDismissed')

const listeners = new Set<() => void>()
function subscribe(cb: () => void) { listeners.add(cb); return () => { listeners.delete(cb) } }
function readDismissed(): boolean {
  try { return localStorage.getItem(JOBS_FIRST_VISIT_KEY) === 'true' } catch { return false }
}
function dismiss(): void {
  try { localStorage.setItem(JOBS_FIRST_VISIT_KEY, 'true') } catch { /* storage unavailable */ }
  listeners.forEach((l) => l())
}

/** `[dismissed, dismiss]`. Server snapshot `true`: never flash the note before
 *  storage is read. */
export function useJobsFirstVisitDismissed(): [boolean, () => void] {
  return [useSyncExternalStore(subscribe, readDismissed, () => true), dismiss]
}
