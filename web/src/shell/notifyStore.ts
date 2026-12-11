import { useSyncExternalStore } from 'react'
import type { ReactNode } from 'react'

export type NotifyKind = 'success' | 'info' | 'warning' | 'error'

export interface NotifyAction {
  label: string
  onClick: () => void | Promise<void>
}

export interface NotifyEntry {
  id: string
  kind: NotifyKind
  title: string
  /** Live only; persisted only via `historyText`. */
  description?: ReactNode
  /** Persisted text form of the description. */
  historyText?: string
  /** Live only (callbacks are never persisted). */
  action?: NotifyAction
  /** Persisted; the button shows only while `action` is live. */
  actionLabel?: string
  actionDone?: boolean
  /** Epoch ms. */
  at: number
  seen: boolean
}

export const NOTIFY_HISTORY_CAP = 50
export const NOTIFY_STORAGE_KEY = 'viberpit.notifications.v1'

type PersistedEntry = Omit<NotifyEntry, 'description' | 'action'>

const KINDS: readonly string[] = ['success', 'info', 'warning', 'error']

function isValidEntry(e: PersistedEntry | null): e is PersistedEntry {
  return (
    !!e &&
    typeof e.id === 'string' &&
    typeof e.title === 'string' &&
    KINDS.includes(e.kind) &&
    Number.isFinite(e.at) &&
    typeof e.seen === 'boolean'
  )
}

function hydrate(): NotifyEntry[] {
  try {
    const raw = localStorage.getItem(NOTIFY_STORAGE_KEY)
    if (!raw) return []
    const parsed: unknown = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    return (parsed as PersistedEntry[])
      .filter(isValidEntry)
      .slice(0, NOTIFY_HISTORY_CAP)
  } catch {
    return []
  }
}

function persist(list: readonly NotifyEntry[]): void {
  try {
    const out: PersistedEntry[] = list.map((e) => {
      const { description, action, ...rest } = e
      void action
      return {
        ...rest,
        historyText: e.historyText ?? (typeof description === 'string' ? description : undefined),
        actionLabel: e.actionLabel ?? action?.label,
      }
    })
    localStorage.setItem(NOTIFY_STORAGE_KEY, JSON.stringify(out))
  } catch {
    // Storage unavailable or full: history stays in memory only.
  }
}

let entries: readonly NotifyEntry[] = hydrate()
let bellCount = 0
const listeners = new Set<() => void>()

function commit(next: readonly NotifyEntry[]): void {
  entries = next
  persist(next)
  listeners.forEach((l) => l())
}

function subscribe(l: () => void): () => void {
  listeners.add(l)
  return () => {
    listeners.delete(l)
  }
}

export function upsertEntry(e: Omit<NotifyEntry, 'seen' | 'at'> & { at?: number }): void {
  const entry: NotifyEntry = {
    ...e,
    actionLabel: e.actionLabel ?? e.action?.label,
    at: e.at ?? Date.now(),
    seen: false,
  }
  commit([entry, ...entries.filter((x) => x.id !== e.id)].slice(0, NOTIFY_HISTORY_CAP))
}

export function markAllSeen(): void {
  if (entries.every((e) => e.seen)) return
  commit(entries.map((e) => (e.seen ? e : { ...e, seen: true })))
}

export function markSeen(id: string): void {
  if (!entries.some((e) => e.id === id && !e.seen)) return
  commit(entries.map((e) => (e.id === id ? { ...e, seen: true } : e)))
}

export async function runAction(id: string): Promise<void> {
  const entry = entries.find((e) => e.id === id)
  if (!entry?.action || entry.actionDone) return
  const { action } = entry
  commit(entries.map((e) => (e.id === id ? { ...e, actionDone: true } : e)))
  // A failing action is reported by the guard `notify.ts` wraps around it
  // (the store cannot import notify.ts without a cycle).
  await action.onClick()
}

export function clearAll(): void {
  commit([])
}

export function useNotifyEntries(): readonly NotifyEntry[] {
  return useSyncExternalStore(subscribe, () => entries)
}

type UnseenSummary = { count: number; hasError: boolean }
let summaryFor: readonly NotifyEntry[] | null = null
let summary: UnseenSummary = { count: 0, hasError: false }

function getSummary(): UnseenSummary {
  if (summaryFor === entries) return summary
  const unseen = entries.filter((e) => !e.seen)
  const next = { count: unseen.length, hasError: unseen.some((e) => e.kind === 'error') }
  if (next.count !== summary.count || next.hasError !== summary.hasError) summary = next
  summaryFor = entries
  return summary
}

export function useUnseenSummary(): UnseenSummary {
  return useSyncExternalStore(subscribe, getSummary)
}

export function registerBell(): () => void {
  bellCount += 1
  let released = false
  return () => {
    if (released) return
    released = true
    bellCount -= 1
  }
}

export function isBellMounted(): boolean {
  return bellCount > 0
}

export function __resetNotifyStoreForTests(opts?: { rehydrate?: boolean }): void {
  entries = opts?.rehydrate ? hydrate() : []
  bellCount = 0
  summaryFor = null
  summary = { count: 0, hasError: false }
  listeners.forEach((l) => l())
}
