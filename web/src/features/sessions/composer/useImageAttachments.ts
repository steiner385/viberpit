// web/src/features/sessions/composer/useImageAttachments.ts
import { useCallback, useState } from 'react'
import type { AgentEngine } from '@/api/types'
import { notify } from '@/shell/notify'
import { maybeConvertHeic } from './heicConvert'
import type { DraftAttachment } from './useSessionDraft'

export const ALLOWED = [
  'image/png', 'image/jpeg', 'image/gif', 'image/webp',
  'application/pdf', 'text/plain', 'text/csv', 'application/json',
  'application/zip',
]
export const MAX_BYTES = 10 * 1024 * 1024
export const MAX_IMAGES = 5

// Codex's `turn/start` has no document modality on the wire (only text and
// localImage — see server/codex/driver.py:_build_inputs); text/CSV/JSON/zip
// are inlined as text, same as Claude, but a PDF has no vetted extraction
// path for either engine and stays refused there. Gating it client-side turns
// a send-then-reject round trip into an immediate, actionable error chip.
const CODEX_UNSUPPORTED = new Set(['application/pdf'])

// One attached image. `key` is a stable local handle for React + removal
// (dedup means two files can resolve to the same server `id`). `id` is the
// DB-backed attachment id returned by POST /api/attachments — the value sent
// in the dispatch/prompt `attachmentIds` payload.
export type Attachment = {
  key: string; id?: string; mime: string; name: string; previewUrl: string; error?: string
}

let _tmpId = 0
const _nextKey = () => `att-${_tmpId++}`

// Error chips never render a thumbnail (see AttachmentChips), so only a
// successful upload allocates an object URL — no orphaned blob: URLs.
const _failed = (file: File, error: string): Attachment =>
  ({ key: _nextKey(), mime: file.type, name: file.name, previewUrl: '', error })

/** A chip for an attachment already uploaded — a restored draft, a shared payload. */
export const draftChip = (a: DraftAttachment): Attachment =>
  ({ key: _nextKey(), id: a.id, mime: a.mime, name: a.name, previewUrl: `/api/attachments/${a.id}` })

/** The one-line notice for attachments refused past `MAX_IMAGES`. */
export const toastRefused = (n: number) => {
  if (n) notify.warning(`${n} file${n > 1 ? 's' : ''} not attached (max ${MAX_IMAGES})`, { pill: true })
}

/** One file through the gates (HEIC conversion, `ALLOWED`, the engine, `MAX_BYTES`)
 *  and `POST /api/attachments`. A refusal or failure comes back as `error`. */
export async function uploadAttachmentFile(original: File, opts?: { engine?: AgentEngine }): Promise<Attachment> {
  let file: File
  try {
    file = await maybeConvertHeic(original)
  } catch {
    return _failed(original, 'Couldn’t read photo')
  }
  if (!ALLOWED.includes(file.type)) return _failed(file, 'Unsupported file type')
  if (opts?.engine === 'codex' && CODEX_UNSUPPORTED.has(file.type)) return _failed(file, 'Not supported by Codex sessions')
  if (file.size > MAX_BYTES) return _failed(file, 'File too large (max 10 MB)')
  try {
    const form = new FormData()
    form.append('file', file)
    const resp = await fetch('/api/attachments', { method: 'POST', body: form })
    if (!resp.ok) throw new Error('upload failed')
    const ref = await resp.json()
    return {
      key: _nextKey(), id: ref.id, mime: ref.mediaType || file.type,
      name: ref.filename || file.name, previewUrl: URL.createObjectURL(file) }
  } catch {
    return _failed(file, 'Upload failed')
  }
}

export function useImageAttachments(initial?: Attachment[], opts?: { engine?: AgentEngine }) {
  const [attachments, setAttachments] = useState<Attachment[]>(initial ?? [])
  const engine = opts?.engine

  const addFiles = useCallback(async (files: FileList | File[]) => {
    let accepted = attachments.length
    for (const file of Array.from(files)) {
      if (accepted++ >= MAX_IMAGES) break
      const a = await uploadAttachmentFile(file, { engine })
      setAttachments((x) => [...x, a])
    }
  }, [attachments.length, engine])

  /** Add already-uploaded refs up to `MAX_IMAGES`; returns how many were refused. */
  const adopt = useCallback((refs: DraftAttachment[]): number => {
    const taken = refs.slice(0, Math.max(0, MAX_IMAGES - attachments.length))
    setAttachments((x) => [...x, ...taken.map(draftChip)])
    return refs.length - taken.length
  }, [attachments.length])

  const remove = useCallback((key: string) => {
    setAttachments((a) => {
      const found = a.find((x) => x.key === key)
      if (found) URL.revokeObjectURL(found.previewUrl)
      return a.filter((x) => x.key !== key)
    })
  }, [])

  const clear = useCallback(() => {
    setAttachments((a) => { a.forEach((x) => URL.revokeObjectURL(x.previewUrl)); return [] })
  }, [])

  // The dispatch/prompt payload: the DB-backed attachment ids of successfully
  // uploaded (non-error) images.
  const refs = useCallback(
    (): string[] => attachments
      .filter((a) => !a.error && a.id)
      .map((a) => a.id as string),
    [attachments])

  return { attachments, addFiles, adopt, remove, clear, refs }
}
