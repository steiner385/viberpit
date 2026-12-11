import { useEffect, useRef, useState, type ReactNode } from 'react'
import { Check, Copy } from 'lucide-react'
import { notify } from '@/shell/notify'
import { copyText } from '@/lib/copyText'
import { cn } from '@/lib/utils'

interface Props {
  /** Exactly what the button copies — the block's source text, not its rendered DOM. */
  text: string
  /** The block itself (a `<pre>`); it should leave room on the right for the button. */
  children: ReactNode
  className?: string
}

/**
 * A transcript text block — a fenced code block, a command's output — with a
 * copy button in its top-right corner, as Claude Desktop has.
 *
 * The button sits on a wrapper, not inside the `<pre>`: the block scrolls
 * (`overflow-auto`), and a button inside it would scroll away with the text.
 * With a pointer that can hover it appears on hover or keyboard focus, so it
 * does not sit over every block; on a touch screen (no hover) it is always
 * shown, since there is no hover to reveal it.
 */
export function CopyableBlock({ text, children, className }: Props) {
  const [copied, setCopied] = useState(false)
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null)

  useEffect(() => () => { if (timer.current) clearTimeout(timer.current) }, [])

  async function onCopy() {
    if (!(await copyText(text))) {
      notify.error("Couldn't copy")
      return
    }
    setCopied(true)
    if (timer.current) clearTimeout(timer.current)
    timer.current = setTimeout(() => setCopied(false), 1500)
  }

  const label = copied ? 'Copied' : 'Copy'
  return (
    <div className={cn('group relative', className)}>
      {children}
      <button
        type="button"
        onClick={() => void onCopy()}
        aria-label={label}
        title={label}
        className={cn(
          'absolute right-1 top-1 inline-flex h-7 w-7 items-center justify-center rounded-md',
          'border border-edge bg-surface/90 text-ink-muted transition-opacity hover:text-ink',
          'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent',
          '[@media(hover:hover)]:opacity-0 group-hover:opacity-100 group-focus-within:opacity-100',
        )}
      >
        {copied ? <Check className="h-3.5 w-3.5" aria-hidden /> : <Copy className="h-3.5 w-3.5" aria-hidden />}
      </button>
      <span className="sr-only" aria-live="polite">{copied ? 'Copied' : ''}</span>
    </div>
  )
}
