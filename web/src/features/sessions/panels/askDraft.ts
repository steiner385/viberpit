import { useCallback, useEffect, useRef, useState } from 'react'
import { storageKey } from '@/lib/storageKey'

/**
 * An unfinished answer to a pending ask (question or permission card), kept in
 * sessionStorage under the ask's id, so a remount resumes it instead of wiping it.
 *
 * Cards remount more often than they look like they should: the pinned panels pick
 * between a single card and a group as questions arrive, a page reload rebuilds the
 * whole tree, and an ask briefly missing from the transcript unmounts its panel (see
 * the reducer's `heldAsks`). Every one of those used to throw away a half-typed
 * reply. Per tab (sessionStorage), and cleared when the answer is sent.
 */
const keyFor = (id: string) => storageKey(`askDraft.${id}`)

/** The `askDraft` key of question `questionId`'s card (QuestionGroup clears it on submit). */
export const questionDraftId = (questionId: string) => `q.${questionId}`

/** Drop the saved draft for `id` — after its answer is sent. */
export function forgetAskDraft(id: string): void {
  try { sessionStorage.removeItem(keyFor(id)) } catch { /* best-effort */ }
}

/** The stored draft, keeping only fields shaped like `empty`'s (storage outlives code versions). */
function load<T extends Record<string, unknown>>(id: string, empty: T): T {
  try {
    const parsed: unknown = JSON.parse(sessionStorage.getItem(keyFor(id)) ?? 'null')
    if (typeof parsed !== 'object' || parsed === null) return empty
    const out: Record<string, unknown> = { ...empty }
    for (const [k, v] of Object.entries(parsed)) {
      const want = empty[k]
      if (k in empty && Array.isArray(want) === Array.isArray(v) && typeof want === typeof v) out[k] = v
    }
    return out as T
  } catch {
    return empty
  }
}

/**
 * `[draft, update, forget]` for the ask `id`. `empty` is the no-draft value: a draft
 * equal to it is not stored. `update` merges a patch; `forget` clears storage and state.
 */
export function useAskDraft<T extends Record<string, unknown>>(id: string, empty: T) {
  const emptyJson = JSON.stringify(empty)
  const [draft, setDraft] = useState<T>(() => load(id, empty))
  // What storage holds now — so a card that never changes never writes (the
  // transcript renders many read-only cards; none of them should touch storage).
  const stored = useRef(JSON.stringify(draft))

  useEffect(() => {
    const json = JSON.stringify(draft)
    if (json === stored.current) return
    stored.current = json
    try {
      if (json === emptyJson) sessionStorage.removeItem(keyFor(id))
      else sessionStorage.setItem(keyFor(id), json)
    } catch { /* best-effort */ }
  }, [draft, id, emptyJson])

  const update = useCallback((patch: Partial<T>) => setDraft((d) => ({ ...d, ...patch })), [])
  const forget = useCallback(() => {
    forgetAskDraft(id)
    stored.current = emptyJson
    setDraft(JSON.parse(emptyJson) as T)
  }, [id, emptyJson])

  return [draft, update, forget] as const
}
