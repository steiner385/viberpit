/**
 * The Browser tab's "Dev servers" list (D-18): the dev servers this session started,
 * each with an Open that goes to the VIEWER's device by the route the server picked
 * for this viewer — a link on this device (`local-link`) or a link over the tailnet
 * (`tailnet-link`) — or no Open at all (`none`) when no link reaches this viewer.
 *
 * The UI never builds or edits a URL: a link opens exactly the server's `url`.
 * Labels and titles are untrusted text (a command line, a page's `<title>`) and
 * render as text.
 */
import { useId, useState } from 'react'
import { ExternalLink } from 'lucide-react'
import { Button } from '@/ui/Button'
import { SectionHeading } from '@/ui/SectionHeading'
import { isSafeHttpUrl } from '@/lib/safeUrl'
import type { DevServer } from '@/api/types'
import { DEV_SERVERS_COPY } from './devServersCopy'

/** Untrusted text is capped before it reaches the DOM, `title` attribute included. */
const TEXT_MAX = 160
const cap = (s: string) => (s.length > TEXT_MAX ? `${s.slice(0, TEXT_MAX)}…` : s)

interface Props {
  /** The detected servers — the Browser tab's query, polled while the tab is shown. */
  servers: DevServer[]
}

export function DevServers({ servers }: Props) {
  const headingId = useId()
  const [error, setError] = useState<{ port: number; copy: string } | null>(null)

  function open(s: DevServer) {
    setError(null)
    if (s.open.kind === 'none') return
    // A link is opened only when it is plainly http(s) — never a `javascript:` URL.
    if (!isSafeHttpUrl(s.open.url)) {
      setError({ port: s.port, copy: DEV_SERVERS_COPY.badLink })
      return
    }
    window.open(s.open.url, '_blank', 'noopener,noreferrer')
  }

  return (
    <section aria-labelledby={headingId} className="flex-1 overflow-y-auto px-3 py-2">
      <SectionHeading id={headingId}>{DEV_SERVERS_COPY.heading}</SectionHeading>
      {servers.length === 0 ? (
        <p className="mt-1 text-sm text-ink-muted">{DEV_SERVERS_COPY.empty}</p>
      ) : (
        <ul className="divide-y divide-edge">
          {servers.map((s) => (
            <li key={s.port} className="flex flex-wrap items-center gap-x-3 gap-y-1 py-2">
              <div className="min-w-0 flex-1">
                <div className="flex min-w-0 items-baseline gap-2">
                  <span className="truncate font-mono text-sm text-ink" title={cap(s.label)}>{cap(s.label)}</span>
                  <span className="shrink-0 font-mono text-xs text-ink-muted">:{s.port}</span>
                </div>
                {s.title && (
                  <p className="truncate text-xs text-ink-muted" title={cap(s.title)}>{cap(s.title)}</p>
                )}
                {s.bind !== 'loopback' && <p className="text-xs text-ink-muted">{DEV_SERVERS_COPY.reachable}</p>}
              </div>
              {s.open.kind === 'none' ? (
                <span className="shrink-0 text-xs text-ink-muted">{DEV_SERVERS_COPY.unavailable}</span>
              ) : (
                <Button
                  size="sm"
                  variant="secondary"
                  className="min-h-target"
                  aria-label={`Open :${s.port} in a new tab`}
                  iconLeft={<ExternalLink size={14} aria-hidden="true" />}
                  onClick={() => open(s)}
                >
                  Open
                </Button>
              )}
              {error?.port === s.port && (
                <p role="alert" className="basis-full text-xs text-danger">{error.copy}</p>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}
