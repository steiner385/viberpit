import { useEffect, useState } from 'react'
import { Monitor } from 'lucide-react'
import { DevServers } from './DevServers'
import type { SessionDevServers } from '@/api/devServers'

const OPEN_FAILED = "Couldn't open a browser for this session."
const OPEN_UNREACHABLE = "Couldn't reach the server to open a browser."

interface Props {
  sessionId: string
  /** "native" | "virtual" | "remote" | null — a native or remote session opens its
   *  windows on a desktop, so the tab offers "Open a browser" for that desktop. */
  displayMode?: 'native' | 'virtual' | 'remote' | null
  /** The fleet host a `remote` session's windows open on. */
  displayTargetHost?: string | null
  host?: string | null
  /** The session's dev servers (D-18), from SessionBody's query: `servers: null` (or
   *  absent) shows no section. */
  devServers?: SessionDevServers
}

/** The session's Browser tab: its dev servers, and for a session whose windows open on
 *  a desktop, the action that opens a browser there. */
export function DevServersTab({ sessionId, displayMode, displayTargetHost, host, devServers }: Props) {
  const [openError, setOpenError] = useState<string | null>(null)
  const native = displayMode === 'native' || displayMode === 'remote'

  // Opening the tab re-asks for the dev servers at once rather than showing the list
  // from the session's last turn end until the first poll tick. React Query's
  // `refetch` is stable, so this runs once per mount (= once per tab open).
  const refetchDevServers = devServers?.refetch
  useEffect(() => { refetchDevServers?.() }, [refetchDevServers])

  async function openBrowser() {
    setOpenError(null)
    try {
      const r = await fetch(`/api/sessions/${sessionId}/browser/open`, { method: 'POST' })
      if (!r.ok) {
        // The endpoint returns 409 for both "no display" and "browser cap reached";
        // distinguish so the user gets actionable copy instead of a silent no-op.
        const body = await r.json().catch(() => ({}))
        setOpenError(
          body?.detail === 'browser cap reached'
            ? 'Too many browser windows are already open for this session.'
            : body?.detail === 'native display unavailable'
              ? 'The host desktop is not available right now (is anyone logged in?).'
              : OPEN_FAILED,
        )
      }
    } catch {
      setOpenError(OPEN_UNREACHABLE)
    }
  }

  const owner = displayMode === 'remote' ? displayTargetHost : host
  const where = owner ? `${owner}'s desktop` : "the server's desktop"

  return (
    <div className="flex h-full w-full flex-col">
      {devServers?.servers && <DevServers servers={devServers.servers} />}
      {native && (
        <div className="flex min-h-0 flex-1 flex-col items-center justify-center gap-3 p-6 text-center text-sm text-ink-muted">
          <Monitor size={28} aria-hidden="true" className="text-ink-muted" />
          <p>This session opens windows on {where}.</p>
          <button type="button" onClick={openBrowser}
            className="rounded-md border border-edge px-3 py-1.5 text-sm font-medium hover:bg-surface-2">
            Open a browser
          </button>
          {openError && <p role="alert" className="text-xs text-danger">{openError}</p>}
        </div>
      )}
    </div>
  )
}
