import { useCallback, useMemo, useState } from 'react'
import { storageKey, migrateStorageKey, migrateStorageNamespace } from '@/lib/storageKey'
import { MAX_IMAGES } from './useImageAttachments'

export interface DraftAttachment { id: string; mime: string; name: string }
export interface SessionDraft { text: string; attachments: DraftAttachment[]; replySource?: 'suggested' }

/** Draft key for the dock's New session prompt, which has no session id yet. */
export const NEW_SESSION_DRAFT_ID = 'new-session'

const EMPTY: SessionDraft = { text: '', attachments: [] }
const keyFor = (sessionId: string) => storageKey(`draft.${sessionId}`)
/** Pre-namespace key (colon-separated). Migrated forward per session id on first read (row 7b). */
const legacyKeyFor = (sessionId: string) => `ccswitch:draft:${sessionId}`

function read(sessionId?: string): SessionDraft {
  if (!sessionId) return { ...EMPTY }
  try {
    migrateStorageNamespace(localStorage, keyFor(sessionId))
    migrateStorageKey(localStorage, legacyKeyFor(sessionId), keyFor(sessionId))
    const raw = localStorage.getItem(keyFor(sessionId))
    if (!raw) return { ...EMPTY }
    const parsed = JSON.parse(raw)
    return {
      ...(parsed.replySource === 'suggested' ? { replySource: 'suggested' as const } : {}),
      text: typeof parsed.text === 'string' ? parsed.text : '',
      attachments: Array.isArray(parsed.attachments) ? parsed.attachments : [],
    }
  } catch {
    return { ...EMPTY }
  }
}

/** Does session `sessionId` have unsent draft text saved (its composer not mounted)? */
export function hasSessionDraft(sessionId: string): boolean {
  return read(sessionId).text.trim() !== ''
}

/** `shared` added to `draft`: as is into an empty one, else after a blank line. No
 *  `shared` text (a share of attachments only) leaves `draft` untouched. */
export function appendShared(draft: string, shared: string): string {
  return !shared ? draft : draft.trim() === '' ? shared : `${draft.trimEnd()}\n\n${shared}`
}

function write(sessionId: string, draft: SessionDraft): void {
  try { localStorage.setItem(keyFor(sessionId), JSON.stringify(draft)) } catch { /* ignore */ }
}

/** Replace session `sessionId`'s saved draft with `text` — Edit & resend (D-9), after it warned. */
export function replaceSessionDraft(sessionId: string, text: string): void {
  write(sessionId, { text, attachments: [] })
}

/**
 * Add `text` and `attachments` to the saved draft of a session whose composer has not
 * mounted yet — what it then reads as `initial`. Merges, never replaces: text via
 * `appendShared`, attachments de-duplicated by id and capped at `MAX_IMAGES`. Returns
 * how many attachments the cap refused. D-8 seeds a fork's (empty) composer with the
 * message it was forked from; a share seeds a session that may hold a draft.
 */
export function seedSessionDraft(sessionId: string, text: string, attachments: DraftAttachment[] = []): number {
  const d = read(sessionId)
  const all = [...d.attachments, ...attachments].filter((a, i, xs) => xs.findIndex((b) => b.id === a.id) === i)
  write(sessionId, { text: appendShared(d.text, text), attachments: all.slice(0, MAX_IMAGES) })
  return Math.max(0, all.length - MAX_IMAGES)
}

/**
 * Per-session unsent-draft store backed by localStorage. `initial` is read once
 * on mount (stable for the component's lifetime); call `save` on change and
 * `clear` on submit. A no-op when `sessionId` is undefined.
 */
export function useSessionDraft(sessionId?: string) {
  // Lazy state initializer reads the persisted draft exactly once on mount —
  // a stable value, and (unlike a ref) safe to read during render.
  const [initial] = useState<SessionDraft>(() => read(sessionId))

  const clear = useCallback(() => {
    if (!sessionId) return
    try { localStorage.removeItem(keyFor(sessionId)) } catch { /* ignore */ }
  }, [sessionId])

  const save = useCallback((draft: SessionDraft) => {
    if (!sessionId) return
    const empty = draft.text.trim() === '' && draft.attachments.length === 0
    if (!empty) return write(sessionId, draft)
    try { localStorage.removeItem(keyFor(sessionId)) } catch { /* ignore quota/availability errors */ }
  }, [sessionId])

  return useMemo(() => ({ initial, save, clear }), [initial, save, clear])
}
