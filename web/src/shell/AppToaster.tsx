import { Toaster } from 'sonner'
import { TOAST_INSET_VARS } from './toastInsets'
import { useToastStrip } from './useViewport'

/**
 * Pills live at the bottom-left of the CONTENT band, raised above the dock
 * (composer) and the session list's footer; on a phone they are a strip at the
 * top of the band. The band and the bottom anchors publish their edges as the
 * `--toast-inset-*` variables (`shell/toastInsets.ts`); these offsets just add
 * a gap.
 *
 * The `max(…, env(safe-area-inset-*))` is the fallback: when the shell is not
 * mounted (a crash — this component sits outside `ErrorBoundary`) the
 * variables are absent and the pill returns to the safe-area viewport edge.
 * Inside a mounted shell the band already sits clear of the safe area, so the
 * `max` is a no-op there.
 */
const TOP = `calc(max(var(${TOAST_INSET_VARS.top}, 0px), env(safe-area-inset-top, 0px)) + 0.5rem)`
const BOTTOM = `calc(max(var(${TOAST_INSET_VARS.bottom}, 0px), env(safe-area-inset-bottom, 0px)) + 0.5rem)`
const LEFT = `calc(max(var(${TOAST_INSET_VARS.left}, 0px), env(safe-area-inset-left, 0px)) + 1rem)`
const RIGHT = `calc(max(var(${TOAST_INSET_VARS.right}, 0px), env(safe-area-inset-right, 0px)) + 1rem)`

/** Desktop pill column: bottom-left of the band, above the dock / list footer. */
const TOASTER_OFFSET = { bottom: BOTTOM, left: LEFT } as const

/**
 * Phone strip. Sonner's `max-width: 600px` media query turns any position into
 * a full-width strip at `--mobile-offset-*`, so the top strip hangs from the
 * band's top. The side insets follow the band (0 on a phone, where there is no
 * rail) plus the TopBar's `px-3`-ish rhythm.
 */
const TOASTER_MOBILE_OFFSET = {
  top: TOP,
  left: `calc(var(${TOAST_INSET_VARS.left}, 0px) + 0.5rem)`,
  right: RIGHT,
} as const

/**
 * The app's one `<Toaster>`. Mounted by `main.tsx` OUTSIDE `<ErrorBoundary>`
 * (a crash must not unmount the surface that reports it) and outside the
 * router (no toast navigates). Keeping the props here rather than inline in
 * `main.tsx` is what lets a test pin them.
 *
 * At most three pills show, stacked rather than expanded: anything beyond that
 * lives in the notification history. `closeButton` gives mouse users a dismiss
 * that does not depend on the timer; touch users swipe.
 */
export function AppToaster() {
  const strip = useToastStrip()
  return (
    <Toaster
      position={strip ? 'top-center' : 'bottom-left'}
      richColors
      closeButton
      theme="system"
      visibleToasts={3}
      expand={false}
      offset={TOASTER_OFFSET}
      mobileOffset={TOASTER_MOBILE_OFFSET}
      toastOptions={{ style: { maxWidth: '360px' } }}
    />
  )
}
