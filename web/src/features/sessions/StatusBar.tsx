import { useEffect, useState } from 'react'
import { cn } from '@/lib/utils'
import { WorkingIndicator } from './WorkingIndicator'
import { statusPresentation } from '@/session/statusTier'

interface Props {
  status: { state: string; count: number }
  connectionState: string
  /** Forwarded to WorkingIndicator to show a sub-agent-specific phrase. */
  subAgentCount?: number
}

/** How long the "Reconnected" note stays after the socket recovers. */
const RECOVERED_NOTE_MS = 4000

export function StatusBar({ status, connectionState, subAgentCount }: Props) {
  const connected = connectionState === 'connected'
  const connectionNote = connected
    ? null
    : connectionState === 'reconnecting'
      ? 'Reconnecting…'
      : 'Disconnected'

  // "Recovered" = came back while mounted, not merely "connected at load" — the
  // same rule as `DaemonRestartBanner`, so the strip says "Reconnected" too
  // (SC 4.1.3). Adjusted during render, then cleared by a timer.
  const [wasConnected, setWasConnected] = useState(connected)
  const [recovered, setRecovered] = useState(false)
  if (connected !== wasConnected) {
    setWasConnected(connected)
    setRecovered(connected)
  }
  useEffect(() => {
    if (!recovered) return
    const t = setTimeout(() => setRecovered(false), RECOVERED_NOTE_MS)
    return () => clearTimeout(t)
  }, [recovered])

  const note = connectionNote ?? (recovered ? 'Reconnected' : null)

  const { tier, label, Icon, textClass } = statusPresentation(status.state)

  return (
    <div
      role="status"
      aria-live="polite"
      aria-atomic="true"
      className={cn(
        'flex items-center gap-2 px-3 py-1 text-xs',
        tier === 'needs-you' || tier === 'error' ? textClass : 'text-ink-muted',
      )}
    >
      {tier === 'busy' ? (
        <WorkingIndicator
          count={status.count}
          subAgentCount={subAgentCount}
          phrase={status.state === 'condensing' ? 'Condensing context' : undefined}
        />
      ) : (
        <span className={cn('inline-flex items-center gap-1', tier !== 'your-turn' && tier !== 'complete' && 'font-medium')}>
          <Icon size={12} aria-hidden="true" />
          {label}
        </span>
      )}
      {/* One span with one class for both notes, so recovery is a single text
          change in the live region: swapping spans, or just the colour class,
          made a reader announce "Reconnected" twice. */}
      {note && (
        <span className="ml-auto font-medium">
          {note}
        </span>
      )}
    </div>
  )
}
