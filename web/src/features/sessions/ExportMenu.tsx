/**
 * ExportMenu — an "Export" button that opens a two-item dropdown menu
 * (Markdown / Raw JSONL) and triggers a transcript download on pick.
 *
 * Markdown is redacted server-side. Raw JSONL streams a native transcript file
 * byte for byte, secrets included (the deliberate exception in the
 * `/export.jsonl` route, #3239), so that pick asks first.
 */
import { useEffect, useRef, useState } from 'react'
import { cn } from '@/lib/utils'
import { downloadTranscript } from '@/api/transcript'
import { useConfirm } from '@/ui/useConfirm'
import { useMenuFocus } from '@/ui/useMenuFocus'

interface Props {
  sessionId: string
}

export function ExportMenu({ sessionId }: Props) {
  const [open, setOpen] = useState(false)
  const { confirm, dialog } = useConfirm()
  const triggerRef = useRef<HTMLButtonElement>(null)
  const { menuRef, onMenuKeyDown, onContainerKeyDown } = useMenuFocus(open, () => setOpen(false), triggerRef)

  // Click outside closes it (the trigger toggles itself, so it is not "outside").
  const rootRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!open) return
    function onDown(e: MouseEvent) {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) setOpen(false)
    }
    document.addEventListener('mousedown', onDown)
    return () => document.removeEventListener('mousedown', onDown)
  }, [open])

  async function pick(format: 'md' | 'jsonl') {
    setOpen(false)
    if (format === 'jsonl') {
      const ok = await confirm({
        title: 'Download the raw transcript?',
        description:
          'Raw JSONL is the unredacted transcript file, so it may contain secrets (API keys, tokens or passwords) that appeared in the session. Choose Markdown for a redacted copy.',
        confirmLabel: 'Download raw',
        tone: 'warning',
      })
      if (!ok) return
    }
    downloadTranscript(sessionId, format)
  }

  return (
    <div className="relative" ref={rootRef} onKeyDown={onContainerKeyDown}>
      <button
        type="button"
        ref={triggerRef}
        aria-label="Export transcript"
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className={cn(
          'inline-flex items-center px-2 py-0.5 rounded-md min-h-7 text-xs',
          'hover:bg-edge active:bg-edge-strong',
          'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent',
          'text-ink-muted',
        )}
      >
        Export
      </button>

      {open && (
        <div
          ref={menuRef}
          role="menu"
          aria-label="Export transcript"
          onKeyDown={onMenuKeyDown}
          className={cn(
            'absolute right-0 top-full z-sticky mt-1 w-36',
            'rounded-md border border-edge bg-surface shadow-lg py-1',
          )}
        >
          <button
            type="button"
            role="menuitem"
            onClick={() => void pick('md')}
            className={cn(
              'w-full text-left px-3 py-1.5 text-xs',
              'hover:bg-surface-raised',
              'text-ink',
              'focus-visible:outline-none focus-visible:bg-surface-raised',
            )}
          >
            Markdown
          </button>
          <button
            type="button"
            role="menuitem"
            onClick={() => void pick('jsonl')}
            className={cn(
              'w-full text-left px-3 py-1.5 text-xs',
              'hover:bg-surface-raised',
              'text-ink',
              'focus-visible:outline-none focus-visible:bg-surface-raised',
            )}
          >
            Raw JSONL
          </button>
        </div>
      )}
      {dialog}
    </div>
  )
}
