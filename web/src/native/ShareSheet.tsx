import { Sheet } from '@/ui/Sheet'
import { Button } from '@/ui/Button'

/** Characters of the shared text the sheet previews. */
export const SHARE_PREVIEW_CHARS = 280

export interface ShareTarget { id: string; name: string; needsYou: boolean }

export interface ShareSheetProps {
  /** The shared text (from another app: rendered as plain text only). */
  text: string | null
  /** One entry per shared file; `thumbUrl` is null until (or unless) it is readable. */
  files: { name: string; thumbUrl: string | null }[]
  /** Existing sessions, in the order to offer them. */
  targets: ShareTarget[]
  busy: boolean
  /** How many files failed to upload, once a choice was made; null before. */
  failed: number | null
  onNew: () => void
  onPick: (id: string) => void
  onContinue: () => void
  /** The Cancel button: drop the share. */
  onCancel: () => void
  /** X, backdrop or Escape: hide the sheet but keep the share (one stray tap must not lose it). */
  onDismiss: () => void
}

const images = (n: number) => `${n} image${n === 1 ? '' : 's'}`

/** "Share to ViberPit": where a share from another app goes. Presentational. */
export function ShareSheet({ text, files, targets, busy, failed, onNew, onPick, onContinue, onCancel, onDismiss }: ShareSheetProps) {
  const preview = text && (text.length > SHARE_PREVIEW_CHARS ? `${text.slice(0, SHARE_PREVIEW_CHARS)}…` : text)
  return (
    <Sheet open side="bottom" title="Share to ViberPit" onClose={onDismiss}>
      <div className="space-y-4">
        {preview && (
          <p data-testid="share-text" className="whitespace-pre-wrap break-words text-sm text-ink-muted line-clamp-6">
            {preview}
          </p>
        )}
        {files.length > 0 && (
          <div className="space-y-2">
            <p className="text-sm text-ink-muted">{images(files.length)}</p>
            <div className="flex gap-2 overflow-x-auto">
              {files.map((f, i) => f.thumbUrl && (
                <img key={i} src={f.thumbUrl} alt={f.name} className="h-16 w-16 shrink-0 rounded-md object-cover" />
              ))}
            </div>
          </div>
        )}
        {failed !== null ? (
          <div className="space-y-3">
            <p role="alert" className="text-sm text-danger">{`${images(failed)} couldn't be uploaded`}</p>
            <div className="flex justify-end gap-3">
              <Button variant="secondary" size="lg" onClick={onCancel} disabled={busy}>Cancel</Button>
              <Button size="lg" onClick={onContinue} disabled={busy}>Continue</Button>
            </div>
          </div>
        ) : (
          <>
            <Button size="lg" className="w-full" onClick={onNew} disabled={busy}>New session</Button>
            {targets.length > 0 && (
              <ul aria-label="Sessions" className="divide-y divide-edge rounded-md border border-edge">
                {targets.map((t) => (
                  <li key={t.id}>
                    <button
                      type="button"
                      onClick={() => onPick(t.id)}
                      disabled={busy}
                      className="flex min-h-target w-full items-center justify-between gap-3 px-3 py-2 text-left text-sm hover:bg-surface-raised disabled:opacity-50"
                    >
                      <span className="truncate">{t.name}</span>
                      {t.needsYou && <span className="shrink-0 text-xs font-medium text-warning">Needs you</span>}
                    </button>
                  </li>
                ))}
              </ul>
            )}
            <Button variant="secondary" size="lg" className="w-full" onClick={onCancel} disabled={busy}>Cancel</Button>
          </>
        )}
      </div>
    </Sheet>
  )
}
