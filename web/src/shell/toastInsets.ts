import * as React from 'react'

/**
 * Where a toast pill is allowed to sit, measured from the layout it must not
 * cover.
 *
 * ## The problem this solves
 *
 * Sonner positions its toaster against the VIEWPORT (`position: fixed`), but
 * every piece of chrome it wants to avoid — `TopBar`, `NavRail`, a pushed
 * drawer, the dock — is an in-flow flex item whose size is never named
 * anywhere. So the toaster could only guess. Pills used to sit top-right and
 * covered page headers; they now sit bottom-left of the content band, which
 * no header occupies, and only the dock and the list footer need clearing.
 *
 * ## The contract
 *
 * Two kinds of element register themselves here:
 *
 * - **`band`** — the one content band between the rail/drawer columns and
 *   below the TopBar and banners (`AppShell`'s list+main wrapper). Its edges
 *   bound the toaster. There is exactly one.
 * - **`bottom`** — chrome pinned to the band's bottom edge that a pill must
 *   sit above: the dock (`PromptDock`'s `app.dock`, the composer) and the
 *   session list's footer. Only anchors that horizontally overlap the pill
 *   column (`PILL_COLUMN_PX` from the band's left) count; the highest one
 *   wins. Register the smallest element that covers the chrome.
 *
 * The result is published as `--toast-inset-top/left/right/bottom` on `:root`,
 * in px, and `AppToaster` folds them into sonner's `offset`/`mobileOffset`.
 * `top` is simply the band's top, which is what the phone's top strip hangs
 * from. CSS variables rather than React state because `AppToaster` is mounted
 * OUTSIDE the app tree (`main.tsx`, outside `ErrorBoundary`): when the shell
 * crashes and unmounts, every anchor unregisters, the variables are removed,
 * and the toaster falls back to the safe-area viewport edge — exactly the
 * surface a crash report needs.
 *
 * Re-measured on every register/unregister, on `ResizeObserver` for each
 * anchor (drawer push, rail toggle, keyboard up, composer growth all change
 * the geometry), and on window resize. Reads are coalesced into one animation
 * frame.
 */

export type ToastAnchorRole = 'band' | 'bottom'

export const TOAST_INSET_VARS = {
  top: '--toast-inset-top',
  left: '--toast-inset-left',
  right: '--toast-inset-right',
  bottom: '--toast-inset-bottom',
} as const

export interface ToastInsets {
  /** px from the viewport top to the band's top edge (the phone strip's origin). */
  top: number
  /** px from the viewport left edge to the band's left edge. */
  left: number
  /** px from the viewport right edge to the band's right edge. */
  right: number
  /** px from the viewport bottom up to where a pill may start: above the dock / list footer. */
  bottom: number
}

/** Width of the band-left column pills occupy: a bottom anchor right of it covers no pill. */
export const PILL_COLUMN_PX = 400

/** Pure: the geometry, so the tests can pin it without a DOM. */
export function computeToastInsets(
  band: DOMRect | null,
  bottoms: readonly DOMRect[],
  viewportWidth: number,
  viewportHeight: number,
): ToastInsets | null {
  if (!band) return null
  let floor = band.bottom
  for (const b of bottoms) {
    // A zero-height rect is an element that is not laid out (`hidden` page,
    // `display: none`) — it covers nothing, so pills need not clear it.
    if (b.height <= 0) continue
    const overlapsColumn = b.left < band.left + PILL_COLUMN_PX && b.right > band.left
    if (overlapsColumn && b.top < floor) floor = b.top
  }
  return {
    top: Math.max(0, band.top),
    left: Math.max(0, band.left),
    right: Math.max(0, viewportWidth - band.right),
    bottom: Math.max(0, viewportHeight - floor),
  }
}

const anchors = new Map<Element, ToastAnchorRole>()
let observer: ResizeObserver | null = null
let frame: number | null = null

function publish(): void {
  let band: DOMRect | null = null
  const bottoms: DOMRect[] = []
  for (const [el, role] of anchors) {
    const r = el.getBoundingClientRect()
    if (role === 'band') band = r
    else bottoms.push(r)
  }
  const insets = computeToastInsets(band, bottoms, window.innerWidth, window.innerHeight)
  const style = document.documentElement.style
  if (!insets) {
    for (const v of Object.values(TOAST_INSET_VARS)) style.removeProperty(v)
    return
  }
  style.setProperty(TOAST_INSET_VARS.top, `${Math.round(insets.top)}px`)
  style.setProperty(TOAST_INSET_VARS.left, `${Math.round(insets.left)}px`)
  style.setProperty(TOAST_INSET_VARS.right, `${Math.round(insets.right)}px`)
  style.setProperty(TOAST_INSET_VARS.bottom, `${Math.round(insets.bottom)}px`)
}

function schedule(): void {
  if (frame !== null) return
  frame = requestAnimationFrame(() => {
    frame = null
    publish()
  })
}

/** Measure and publish now, discarding any pending frame. Tests; nothing in the app needs it. */
export function flushToastInsets(): void {
  if (frame !== null) {
    cancelAnimationFrame(frame)
    frame = null
  }
  publish()
}

/**
 * Register `el` as a toast anchor. Returns the unregister function.
 * Prefer `useToastAnchor` from a component; this is the primitive under it.
 */
export function registerToastAnchor(el: Element, role: ToastAnchorRole): () => void {
  if (anchors.size === 0) window.addEventListener('resize', schedule)
  anchors.set(el, role)
  observer ??= new ResizeObserver(schedule)
  observer.observe(el)
  schedule()
  return () => {
    anchors.delete(el)
    observer?.unobserve(el)
    if (anchors.size === 0) window.removeEventListener('resize', schedule)
    schedule()
  }
}

/**
 * A callback ref that registers the element for the toaster's lifetime on the
 * page. React 19 calls the cleanup a callback ref returns on unmount, so the
 * register/unregister pair lives in one place.
 */
export function useToastAnchor(role: ToastAnchorRole): (el: HTMLElement | null) => (() => void) | undefined {
  return React.useCallback((el: HTMLElement | null) => (el ? registerToastAnchor(el, role) : undefined), [role])
}
