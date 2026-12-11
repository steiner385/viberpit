/* eslint-disable react-refresh/only-export-components -- mixed export file: the
   provider component lives beside the hook that reads it and the mode/tier
   tables it is built from. Same convention as shell/theme.tsx and
   shell/InteractionContext.tsx. */
import * as React from 'react'
import type { NavId } from './navDefs'

/**
 * Subscribe to a CSS media query. Returns false when matchMedia is unavailable
 * (e.g. jsdom in tests) so consumers default to the narrow/mobile branch.
 *
 * Module-private: this is the one permitted layout matchMedia reader (see the
 * guard in useViewport.test.tsx), so nothing outside this file may import it.
 */
function useMediaQuery(query: string): boolean {
  const getMatch = () =>
    typeof window !== 'undefined' && typeof window.matchMedia === 'function'
      ? window.matchMedia(query).matches
      : false

  const [matches, setMatches] = React.useState<boolean>(getMatch)

  React.useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return
    const mql = window.matchMedia(query)
    const onChange = () => setMatches(mql.matches)
    onChange()
    mql.addEventListener('change', onChange)
    return () => mql.removeEventListener('change', onChange)
  }, [query])

  return matches
}

/**
 * True where sonner swaps its pill column for a full-width strip (its own
 * `max-width: 600px` breakpoint). `AppToaster` sits outside `ViewportProvider`
 * (a crash must not unmount it), so this reads the query directly rather than
 * the context; it lives here because this file is the one permitted layout
 * media-query reader.
 */
export function useToastStrip(): boolean {
  return useMediaQuery('(max-width: 600px)')
}

/**
 * Every layout mode, as a value — `AppShell`'s region-visibility matrix has to
 * enumerate them (7 regions × every mode), and a hand-written list in the test
 * would go stale the day a mode is added, leaving the new mode's whole column
 * unasserted while the suite stayed green. `LayoutMode` is derived from it, the
 * same way `NavId` is derived from `NAV_DEFS` (ruling R6), so the value and the
 * type cannot disagree.
 */
export const LAYOUT_MODES = ['phone', 'tablet', 'desktop', 'kiosk'] as const
export type LayoutMode = (typeof LAYOUT_MODES)[number]

export const WIDTH_TIERS = ['phone', 'tablet', 'desktop', 'wide'] as const
export type WidthTier = (typeof WIDTH_TIERS)[number]

/**
 * The kiosk half of the viewport, supplied by AppShell (see shell/kiosk.ts).
 *
 * `pages` is `NavId[]`, not `string[]`: `parsePages` already guarantees every
 * entry is a kiosk-safe section id, and `AppShell`'s `KioskPageGuard` indexes
 * `NAV_BY_ID` with `pages[0]` to find where to send a kiosk URL that landed on a
 * section kiosk is not allowed on. Widening it here would put a second, looser
 * answer to "what is in `pages`" one module away from the one that builds it.
 */
export interface ViewportKiosk {
  enabled: boolean
  cycleSeconds: number
  pages: readonly NavId[]
}

export interface Viewport {
  mode: LayoutMode
  /** Always the real width tier, even in kiosk — kiosk layouts use it for column counts. */
  width: WidthTier
  /**
   * `app.drawer` is a grid column (`Sheet mode="push"`) rather than an overlay.
   *
   * D13's threshold — `width === 'wide' || (desktop && ≥1280)` — falls BETWEEN
   * the tier breakpoints, so it cannot be derived from `width` by a consumer.
   * It is answered here rather than by `DrawerHost` because this module is the
   * only permitted layout `matchMedia` reader (see the guard in
   * `useViewport.test.tsx`), and because a threshold owned by its one consumer
   * is a threshold the next consumer copies slightly wrong.
   */
  drawerPushes: boolean
  coarsePointer: boolean
  /** `(orientation: portrait)`. Settings uses it: tablet-portrait drills like phone (spec §6.1). */
  portrait: boolean
  /** `(prefers-reduced-motion: reduce)`. SessionCard/CardFrame degrade pulses and the
   *  swipe transition to static under this rather than each reading the query itself. */
  reducedMotion: boolean
  kiosk: ViewportKiosk | null
}

const ViewportContext = React.createContext<Viewport | null>(null)

/**
 * The ONLY module that reads matchMedia for layout (umbrella §4.1).
 *
 * Deliberately exempt, because they are not layout queries:
 *   - shell/theme.tsx                                 (prefers-color-scheme; the theme
 *     provider is the one legitimate other matchMedia subscriber)
 *   - session/brailleSpinner.ts, pipeline/motion.ts    (prefers-reduced-motion, but as
 *     plain functions that cannot consume a React context)
 */
export function ViewportProvider({
  kiosk,
  children,
}: {
  kiosk: ViewportKiosk | null
  children: React.ReactNode
}) {
  const atTablet = useMediaQuery('(min-width: 768px)')
  const atDesktop = useMediaQuery('(min-width: 1024px)')
  const atDrawerPush = useMediaQuery('(min-width: 1280px)')
  const atWide = useMediaQuery('(min-width: 1440px)')
  const coarsePointer = useMediaQuery('(pointer: coarse)')
  const portrait = useMediaQuery('(orientation: portrait)')
  const reducedMotion = useMediaQuery('(prefers-reduced-motion: reduce)')

  const value = React.useMemo<Viewport>(() => {
    const width: WidthTier = atWide ? 'wide' : atDesktop ? 'desktop' : atTablet ? 'tablet' : 'phone'
    const natural: LayoutMode = atDesktop ? 'desktop' : atTablet ? 'tablet' : 'phone'
    return {
      mode: kiosk?.enabled ? 'kiosk' : natural,
      width,
      // `wide` is ≥1440, so it is already inside ≥1280; the disjunction in D13
      // collapses to the one query rather than needing both.
      drawerPushes: atDrawerPush,
      coarsePointer,
      portrait,
      reducedMotion,
      kiosk: kiosk ?? null,
    }
  }, [atTablet, atDesktop, atDrawerPush, atWide, coarsePointer, portrait, reducedMotion, kiosk])

  return <ViewportContext.Provider value={value}>{children}</ViewportContext.Provider>
}

// Colocating the hook with its provider is the conventional pattern (see shell/theme.tsx).
export function useViewport(): Viewport {
  const v = React.useContext(ViewportContext)
  if (!v) throw new Error('useViewport must be used within a ViewportProvider')
  return v
}
