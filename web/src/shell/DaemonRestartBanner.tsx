import { useState } from 'react'
import { createPortal } from 'react-dom'
import { Loader2 } from 'lucide-react'
import { Banner } from '@/ui/Banner'
import { getOverlayRoot } from '@/ui/portal'
import { useDaemonReachable } from '@/hooks/useDaemonReachable'
import { useEpochRestart } from '@/hooks/useEpochRestart'

/**
 * Non-modal banner shown while the session daemon is restarting or unreachable.
 *
 * Two triggers, and the copy names which (2026-09-29 re-critique: one word,
 * "Back in a moment…", for both a planned restart and an outage the app could
 * not explain — including a misconfigured proxy answering `/healthz` with HTML):
 *  - WS close code 1012 (epoch change / planned restart) → immediate via
 *    useEpochRestart. The daemon IS coming back; say so.
 *  - /healthz polling → catches unplanned outages via useDaemonReachable. The
 *    app knows only that the check failed and that it retries every 10 s; it
 *    does not know why, or whether sessions are affected, so it claims neither.
 *
 * Auto-clears once /healthz reports daemon healthy — no manual dismiss needed.
 *
 * Announced through a PERSISTENT status region, not the banner (#1416, J8). The
 * banner used to be the live region itself, which made both halves of an outage
 * silent to a screen reader: it was inserted already holding its text (a status
 * region must exist before its content changes to be read reliably), and on
 * recovery it was simply removed. The region below is mounted for as long as
 * this component is, says the outage when it starts and "Reconnected…" when it
 * ends; the visual banner is `role="none"` so the outage is not read twice. It
 * portals to the overlay root because an always-present child here would stop
 * `BannerStack`'s `[&:empty]:hidden` from collapsing the empty stack.
 *
 * Renders IN FLOW inside the shell's `BannerStack`, never `fixed`. It used to
 * be `fixed top-0 z-50`, which put it on the same screen band as the toaster
 * and the session top bar; the `pointer-events-none` hack that stopped it
 * eating the "Back to session list" click (#620) only existed because of that.
 * In flow it pushes content down instead of covering it, and there is nothing
 * beneath it to intercept.
 */
export const RESTARTING_COPY = 'Restarting the session daemon — back in a moment…'
export const UNREACHABLE_COPY = 'Can’t reach the session daemon — retrying every 10 s…'
export const RECOVERED_COPY = 'Reconnected to the session daemon.'

export function DaemonRestartBanner() {
  const epochRestart = useEpochRestart()
  const daemonOk = useDaemonReachable()
  const down = !daemonOk || epochRestart
  const copy = epochRestart ? RESTARTING_COPY : UNREACHABLE_COPY
  // "Recovered" = came back up while this was mounted, not merely "up at load".
  // Adjusted during render (React's pattern for state derived from a prop change),
  // as `ConfirmDialog` does, rather than setState in an effect.
  const [wasDown, setWasDown] = useState(down)
  const [recovered, setRecovered] = useState(false)
  if (down !== wasDown) {
    setWasDown(down)
    setRecovered(!down)
  }
  const announcement = down ? copy : recovered ? RECOVERED_COPY : ''
  return (
    <>
      {createPortal(<div role="status" className="sr-only">{announcement}</div>, getOverlayRoot())}
      {down && (
        <Banner
          tone="warning"
          role="none"
          title={copy}
          // motion-reduce: the one animation that survived reduced-motion emulation
          // in the re-critique's sweep was this spinner.
          icon={<Loader2 size={16} className="animate-spin motion-reduce:animate-none" aria-hidden="true" />}
          className="items-center"
        />
      )}
    </>
  )
}
