/**
 * Pure: the pending share's description (`parseShare`), and one shared file pulled
 * from the shell in base64 chunks, checked and turned into a `File` for the web's
 * own upload code (`readSharedFile`). Everything about the share comes
 * from another app and is untrusted — the type, the size and above all the name.
 */
import { SHARE_LIMITS, type NativeBridge } from './bridge'

/** File extension per shared image type. Its keys are the contract's
 *  `limits.shareImageTypes` (`SHARE_LIMITS`; `shareTransfer.test.ts` checks).
 *  HEIC/HEIF are converted by the upload path. */
export const SHARE_IMAGE_TYPES: Readonly<Record<string, string>> = {
  'image/png': 'png',
  'image/jpeg': 'jpg',
  'image/gif': 'gif',
  'image/webp': 'webp',
  'image/heic': 'heic',
  'image/heif': 'heif',
}

export interface SharedFileMeta { name: string; mime: string; size: number }

const MAX_NAME = 100

/**
 * A safe `File` name for a sender-supplied `name`: no path, no control or reserved
 * characters, at most 100 characters, and always ending in `mime`'s extension (so a
 * name like `x.html` cannot pass for anything but the image it is).
 */
export function sharedFileName(name: unknown, mime: string, index: number): string {
  const ext = isShareImageType(mime) ? SHARE_IMAGE_TYPES[mime] : 'bin'
  const raw = typeof name === 'string' ? name : ''
  // eslint-disable-next-line no-control-regex -- stripping control characters is the point
  const base = (raw.split(/[/\\]/).pop() ?? '').replace(/[\u0000-\u001f\u007f]/g, '')
    .replace(/[<>:"|?*]/g, '_').trim().replace(/^\.+/, '')
  const stem = (base || `shared-${index + 1}`).replace(ext === 'jpg' ? /\.jpe?g$/i : new RegExp(`\\.${ext}$`, 'i'), '')
  return `${stem.slice(0, MAX_NAME - ext.length - 1)}.${ext}`
}

/** Is `mime` one of `SHARE_IMAGE_TYPES` (own keys only: `toString` is not a type)? */
export function isShareImageType(mime: unknown): mime is string {
  return typeof mime === 'string' && Object.hasOwn(SHARE_IMAGE_TYPES, mime)
}

/** The longest base64 a `shareChunkBytes` chunk can be. */
const MAX_CHUNK_BASE64 = 4 * Math.ceil(SHARE_LIMITS.shareChunkBytes / 3)

function decode(chunk: string): Uint8Array<ArrayBuffer> {
  // Checked before `atob`, so an oversized reply is never decoded.
  if (chunk.length > MAX_CHUNK_BASE64) throw new Error('shared file chunk not allowed')
  const bin = atob(chunk)
  const out = new Uint8Array(bin.length)
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i)
  return out
}

/**
 * Read file `index` of share `shareId` from offset 0 until the shell answers `""`.
 * Rejects for a type outside `SHARE_IMAGE_TYPES`, a declared size over the limit,
 * a chunk over `shareChunkBytes`, a total past the declared size (before asking for
 * more) or a total short of it.
 */
export async function readSharedFile(
  bridge: Pick<NativeBridge, 'readShareChunk'>, shareId: string, index: number, meta: SharedFileMeta,
): Promise<File> {
  if (!isShareImageType(meta.mime)) throw new Error('shared file type not allowed')
  const limit = Math.min(meta.size, SHARE_LIMITS.shareMaxFileBytes)
  if (!Number.isSafeInteger(meta.size) || meta.size < 0 || meta.size > limit) throw new Error('shared file size not allowed')
  const parts: Uint8Array<ArrayBuffer>[] = []
  let total = 0
  for (;;) {
    const chunk = await bridge.readShareChunk(shareId, String(index), String(total))
    if (chunk === '') break
    const bytes = decode(chunk)
    if (bytes.length === 0 || bytes.length > SHARE_LIMITS.shareChunkBytes) throw new Error('shared file chunk not allowed')
    total += bytes.length
    if (total > limit) throw new Error('shared file larger than its size')
    parts.push(bytes)
  }
  if (total !== meta.size) throw new Error('shared file size mismatch')
  return new File(parts, sharedFileName(meta.name, meta.mime, index), { type: meta.mime })
}

export interface PendingShare { id: string; text: string | null; files: SharedFileMeta[] }

/** `'none'`, a usable share, or `{ bad }` (the id to finish, when there is one). */
type Parsed = 'none' | PendingShare | { bad: string | null }

const isFileMeta = (f: unknown): f is SharedFileMeta => {
  if (typeof f !== 'object' || f === null) return false
  const { name, mime, size } = f as Record<string, unknown>
  return typeof name === 'string' && typeof mime === 'string' && typeof size === 'number'
}

/** `pendingShare()`'s answer, read defensively: the shell relays another app's input. */
export function parseShare(raw: string): Parsed {
  let v: unknown
  try {
    v = JSON.parse(raw)
  } catch {
    return { bad: null }
  }
  if (v === null) return 'none'
  if (typeof v !== 'object' || Array.isArray(v)) return { bad: null }
  const { id, text, files } = v as Record<string, unknown>
  if (typeof id !== 'string' || id === '') return { bad: null }
  const textOk = text === null || (typeof text === 'string' && text.length <= SHARE_LIMITS.shareMaxTextChars)
  const filesOk = Array.isArray(files) && files.length <= SHARE_LIMITS.shareMaxFiles && files.every(isFileMeta)
  if (!textOk || !filesOk || (!text && files.length === 0)) return { bad: id }
  return { id, text: text || null, files: files.map((f) => ({ name: f.name, mime: f.mime, size: f.size })) }
}
