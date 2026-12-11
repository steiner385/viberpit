/** The rewind toasts (D-9), on the lazy chunk beside the copy they read. */
import { notify } from '@/shell/notify'
import * as copy from './rewindCopy'

/** One error toast: `code`'s copy from `rewindCopy`, else the server's `message`, else
 *  the fallback. The caller reads both off the error (`useRewind:failRewind`), so this
 *  chunk needs none of the API modules. */
export function toastRewindError(code: string | null, message: string, undo: boolean, failed: readonly string[]): void {
  const mapped = undo && code === 'REWIND_FAILED' ? copy.undoFailed(failed)
    : code !== null ? copy.REWIND_ERROR_MESSAGES[code] : undefined
  notify.error(mapped ?? (message || (undo ? copy.UNDO_FAILED_FALLBACK : copy.REWIND_FAILED_FALLBACK)))
}

/** An undo that left some paths alone lists them. */
export function toastUndoSkipped(paths: readonly string[]): void {
  notify.warning(copy.undoSkipped(paths), { pill: true })
}

/** `/rewind` that opens nothing: busy, or no prompt to rewind to. */
export function toastNoPicker(busy: boolean): void {
  notify.warning(busy ? copy.REWIND_ERROR_MESSAGES.REWIND_BUSY : copy.REWIND_NOTHING, { pill: true })
}
