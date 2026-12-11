/* eslint-disable react-refresh/only-export-components -- mixed export file: the
   shell component and the region-visibility matrix it is built from. Splitting
   them would put the layout and the rule that decides what the layout contains
   in two files, which is the drift this module exists to prevent. */
import * as React from 'react'
import { Navigate, useLocation, useNavigate } from 'react-router-dom'
import { cn } from '@/lib/utils'
import { DeployControllerProvider } from '@/lib/deployController'
import { BannerStack, type BannerStackItem } from '@/ui/BannerStack'
import {
  useAccounts, useCloseSession, useConfig, usePermanentDeleteSession,
  useRenameSession, useSendPrompt, useSessions,
} from '@/api/hooks'
import { useAssistantNoticeToasts } from '@/api/assistant'
import { useAuthMe } from '@/api/auth'
import { inNativeApp } from '@/native/present'
import { lazyOrNull } from '@/native/lazyOrNull'
import type { NativeHostProps } from '@/native/NativeHost'
import { setSessionSocketsAllowed } from '@/ws/client'
import { RenameDialog } from '@/features/sessions/RenameDialog'
import { PermanentDeleteDialog } from '@/features/sessions/list/PermanentDeleteDialog'
import type { DispatchRequest } from '@/features/sessions/list/DispatchBar'
import { useSessionListState } from '@/features/sessions/useSessionListState'
import type { SessionListColumnProps } from '@/features/sessions/SessionListColumn'
import { useRoadmapWorkspace } from '@/features/roadmap/useRoadmapWorkspace'
import { useDeliveryWorkspace } from '@/features/delivery/useDeliveryWorkspace'
import { isPendingSessionId } from '@/lib/pendingSessions'
import { isPreSpawnStatus, isSnoozed } from '@/api/types'
import { setServerSttEnabled } from '@/lib/sttCapability'
import { focusAllowsTranscriptSearch, textEntryClaimsKey } from '@/lib/detachKeyGuard'
import { nextSessionAfterClose } from '@/session/nextAfterArchive'
import { stepSessionId } from '@/session/listStep'
import { NO_FILTERS, isFiltered } from '@/session/listFilters'
import { groupKeyOf } from '@/session/ordering'
import { LIVE_SPEC } from '@/session/useSessionOrdering'
import {
  BACKGROUND_PATH, SESSIONS_PATH, archivedSessionPath, listScopeForPath, readerRouteForPath, sessionPath,
  type ListScope,
} from '@/session/sessionNavState'
import { useDrawerName, useOpenDrawer, type DrawerName } from './drawerParam'
import { InteractionProvider } from './InteractionContext'
import { readKioskConfig } from './kiosk'
import { listColumnFor } from './listColumns'
import { NAV_BY_ID, isKioskSafePath, navDefForPath } from './navDefs'
import { useAttractCycle } from './useAttractCycle'
import { useIdleCursor } from './useIdleCursor'
import { useWakeLock } from './useWakeLock'
import { useOpenItem, useOpenSessionId } from './openSessionId'
import {
  SessionGestureProvider, useSessionGestureHandle, usePromptRowMenusHandle, useTranscriptJumpHandle,
} from './sessionGestures'
import { SessionListNavProvider } from './sessionListNav'
import { AssistantRequestProvider } from './assistantGestures'
import { displayNameOf } from '@/session/displayName'
import { altDigit, type ShortcutContext } from './shortcuts'
import { overlayIsOpen } from './useOverlayState'
import { useShortcuts, type ShortcutHandlers } from './useShortcuts'
import type { PaletteHost } from '@/features/palette/paletteHost'
import { useToastAnchor } from './toastInsets'
import { useAppBanners } from './useAppBanners'
import { ViewportProvider, useViewport, type LayoutMode } from './useViewport'
import { ContextList } from './regions/ContextList'
import { DrawerHost } from './regions/DrawerHost'
import { NavBar } from './regions/NavBar'
import { NavRail } from './regions/NavRail'
import { Overlays } from './regions/Overlays'
import { PageHost } from './regions/PageHost'
import { PromptDock } from './regions/PromptDock'
import { TopBar } from './regions/TopBar'
import { WebVitalsCollector } from '@/obs/WebVitalsCollector'

/** Android-only; never downloaded by a plain browser (see `native/present`). */
const NativeHost = lazyOrNull<NativeHostProps>(() => import('@/native/NativeHost'))

/**
 * `AppShell` — one shell for every layout mode, replacing the `Dashboard` /
 * `DesktopShell` fork in `App.tsx` (Task 17 performs the swap).
 *
 * ## Regions are placed by a table, not by nested conditionals
 *
 * Which regions exist in which mode is `REGION_VISIBILITY` below — pure
 * predicates over a `RegionContext`, exported so `visibilityMatrix.test.tsx`
 * can assert all 28 mode × region cells directly. The JSX asks the table; it
 * never re-derives a rule. That matters because the two shells this replaces
 * each carried their OWN answer to "is there a sidebar", "is there a prompt
 * bar", "is there a header" — which is how the phone layout came to have a
 * Runner picker the desktop layout did not, and the desktop layout a
 * `PendingApprovalSection` the phone never showed.
 *
 * ## What the shell owns, and why
 *
 * The Sessions list state (`useSessionListState`) is held HERE rather than in
 * `ContextList`, because `PromptDock` drives the same cursor: ↑/↓ typed at the
 * prompt move the highlight the list column renders, and the shell's own
 * Alt+[ / Alt+] / Alt+1–9 walk the list's order (`SessionListNavProvider`). One handle,
 * two regions — both old shells did the same and it is the reason the list and
 * the prompt never disagreed within a shell.
 *
 * The destructive-action dialogs (rename, permanent delete) are here for the
 * same reason they were in both old shells: the row that asks for them lives in
 * `app.list`, the confirmation is app-modal, and the advance-to-neighbour that
 * follows a delete is a NAVIGATION, which is the shell's business. They portal
 * to the overlay root, so they render inside `app.overlays` by construction —
 * `Overlays` does not need to know they exist.
 */

/** Every region the shell can place. `RegionId` is derived from it, so the
 *  matrix, the tests and the type cannot list different regions. */
export const REGION_IDS = [
  'app.banners', 'app.rail', 'app.list', 'app.main', 'app.dock', 'app.drawer', 'app.overlays',
] as const

export type RegionId = (typeof REGION_IDS)[number]

/** Everything the visibility rules are allowed to depend on. */
export interface RegionContext {
  mode: LayoutMode
  /** `navDefForPath(pathname)?.hasList` — never a hardcoded list of sections. */
  hasList: boolean
  /** `useOpenItem() !== null` — a detail view (live or archived) is open. */
  itemOpen: boolean
  /** The current section is Sessions (DEC-10 gates the dock on it). */
  inSessions: boolean
  /** `readerRouteForPath(pathname) !== null` — a Reader page (archived
   *  transcript, sub-agent drill-down) is open. Readers have no composer, so
   *  the dock is hidden behind them (page-migration §2.2, finish-line row 6). */
  reader: boolean
  /** The open drawer, or null. An unrecognised `?drawer=` reads as null. */
  drawer: DrawerName | null
}

/**
 * The matrix from umbrella §4.2, as data.
 *
 * Kiosk is `mode !== 'kiosk'` four times over rather than a `kioskRegions` set,
 * because the SHAPE of the rule is per region: the banners region stays and its
 * CONTENTS are filtered by tone (`bannersForMode`, applied where the shell hands
 * the items to `BannerStack`), while the rail, list, dock and drawer are absent
 * outright. Collapsing those into one "kiosk hides these"
 * list would lose that distinction the first time someone read it.
 */
export const REGION_VISIBILITY: Record<RegionId, (c: RegionContext) => boolean> = {
  // Kiosk FILTERS the stack to `tone === 'danger'` (`bannersForMode` below); it
  // does not hide the region, so a wall display can still shout that the daemon
  // is down. With no danger banner live the region renders with zero children
  // and `BannerStack`'s `[&:empty]:hidden` collapses it.
  'app.banners': () => true,
  'app.rail': (c) => c.mode !== 'kiosk',
  // Desktop is master-detail — the list stays beside an open item. Phone and
  // tablet give the one band to the item instead.
  'app.list': (c) => c.mode !== 'kiosk' && c.hasList && (c.mode === 'desktop' || !c.itemOpen),
  'app.main': () => true,
  'app.dock': (c) => c.mode !== 'kiosk' && c.inSessions && !c.reader,
  'app.drawer': (c) => c.mode !== 'kiosk' && c.drawer !== null,
  'app.overlays': () => true,
}

/**
 * The `D` cell of §4.2's matrix, as a function. Two rules, both keeping
 * `app.banners` MOUNTED and narrowing what goes in it.
 *
 * **Kiosk narrows by tone.** A wall display has nobody in front of it, so an
 * advisory ("a new version is available", "messages are held") is noise that
 * occupies the top of a screen read from ten feet away, possibly for days. Only
 * the two things a passer-by must act on — the daemon being down and every
 * account being rate-limited, both `danger` in `useAppBanners` — earn that
 * space.
 *
 * An item with no `tone` is documented as "treated as 'info'" by
 * `BannerStackItem`, and `!== 'danger'` gives it exactly that treatment: a new
 * banner declared without a tone is filtered OUT of kiosk rather than defaulting
 * onto a wall display unreviewed.
 *
 * **Every mode narrows by `hideOn`.** A banner names the modes where it costs
 * more room than it earns; today only `deploy` does, naming `'phone'`, because
 * it is the tallest item in the stack and has a full home at Settings › Deploy.
 * The two rules COMPOSE — kiosk keeps a `danger` banner that also lists
 * `'phone'`, since hiding it is a phone-sized-screen judgement, not a
 * wall-display one.
 *
 * Exported so both filters can be asserted as rules, the same way
 * `REGION_VISIBILITY` is.
 */
export function bannersForMode(items: BannerStackItem[], mode: LayoutMode): BannerStackItem[] {
  const shown = mode === 'kiosk' ? items.filter((i) => i.tone === 'danger') : items
  return shown.filter((i) => !i.hideOn?.includes(mode))
}

/**
 * Kiosk's type scale, applied as an inline `--scale` on `<html>`.
 *
 * `index.css` defines `--scale: 1` on `:root` and every `--fs-*` step is
 * `calc(<rem> * var(--scale))`, so overriding this ONE custom property enlarges
 * the whole type scale coherently. Nothing else is needed, and nothing else
 * should be added: a second kiosk-only size rule somewhere in the tree is how
 * two type scales come to exist.
 */
export const KIOSK_SCALE = '1.25'

export function AppShell() {
  // Read once at mount: a wall display changes its kiosk URL by reloading, and
  // re-reading on every render would let a mid-session `?kiosk=1` flip the whole
  // interaction model under a user's hands.
  const [urlKiosk] = React.useState(readKioskConfig)
  // The client follows the server (#1408 FR-G10.8): a display-scoped session is
  // a kiosk even with `?kiosk=1` stripped from the URL. The reverse never
  // holds — `?kiosk=1` on a full session is a layout, not a privilege change.
  // `readKioskConfig` stays a URL parser; scope is folded in only here.
  const me = useAuthMe()
  const display = me.data?.scope === 'display'
  const kiosk = React.useMemo(
    () => (display && !urlKiosk.enabled ? { ...urlKiosk, enabled: true } : urlKiosk),
    [display, urlKiosk],
  )
  // `/ws` is held until the scope is KNOWN, so a display whose URL lost
  // `?kiosk=1` never opens it either (FR-G10.6, AC-G10.8). A failed `/auth/me`
  // is "known" — it falls back to today's behaviour rather than a dead socket.
  // The hold is applied during render: children call `getSessionSocket()` while
  // rendering and their effects run before this component's, so nothing later
  // is early enough. It emits nothing, so it is render-safe and idempotent.
  // The release connects (and emits), so it waits for the layout effect.
  // "Known" latches on the first settle: TanStack resets a data-less errored
  // query to status 'pending' on every refetch (interval, focus, a later
  // observer mounting), and `isPending` alone would then destroy the socket a
  // mounted session view already holds — its attach never reaches a server.
  // `errorUpdatedAt` survives that reset; `data`, once present, never leaves.
  const scopeKnown = !me.isPending || me.errorUpdatedAt > 0
  const socketsAllowed = !kiosk.enabled && scopeKnown
  if (!socketsAllowed) setSessionSocketsAllowed(false)
  React.useLayoutEffect(() => {
    if (socketsAllowed) setSessionSocketsAllowed(true)
  }, [socketsAllowed])
  return (
    <ViewportProvider kiosk={kiosk}>
      <InteractionProvider interactive={!kiosk.enabled}>
        {/* `Overlays` throws without this provider (it hosts `DeployOverlay`),
            and `DeploySection` — mounted from the Settings page — must share the
            same controller instance, so it wraps the whole shell. */}
        <DeployControllerProvider>
          {/* The bridge the open session publishes its keyboard gestures through
              — see `shell/sessionGestures`. It wraps the guard so the handle
              survives the kiosk redirect rather than being recreated by it. */}
          <SessionGestureProvider>
            {/* `/btw`'s open-and-send slot (D-12): the dock composer writes it, the
                drawer's AssistantSheet takes it — siblings, so it wraps both. */}
            <AssistantRequestProvider>
              <KioskPageGuard>
                <AppShellInner />
              </KioskPageGuard>
            </AssistantRequestProvider>
          </SessionGestureProvider>
        </DeployControllerProvider>
      </InteractionProvider>
    </ViewportProvider>
  )
}

/**
 * Kiosk may only ever be ON a kiosk-safe section.
 *
 * `NavDef.showInKiosk` is the "verified read-only" claim (its docstring carries
 * the criterion), and `shell/kiosk.ts` filters `?pages=` through it — but a wall
 * display is LAUNCHED at a URL, and nothing stopped that URL being
 * `/sessions/abc?kiosk=1` or `/archived?kiosk=1`. Kiosk mode there is the worst
 * of both worlds: the rail is gone so nobody can navigate away, `Dialog` refuses
 * to open so a destructive button goes silently inert, and the ungated action
 * buttons — Archive, Unarchive, a pending permission card — stay live for any
 * passer-by. So the flag gates the ROUTE too, not just the attract cycle.
 *
 * The redirect target is the first configured kiosk page; `parsePages`
 * guarantees `pages` is non-empty and every id in it is kiosk-safe, so this
 * cannot loop. The search string is carried over so `?kiosk=1` (and `?cycle=`,
 * `?theme=`) survive a reload of the redirected URL.
 *
 * This is also the first production reader of the `kiosk` payload
 * `ViewportProvider` has been carrying.
 */
function KioskPageGuard({ children }: { children: React.ReactNode }) {
  const { kiosk } = useViewport()
  const { pathname, search } = useLocation()
  if (!kiosk?.enabled) return <>{children}</>
  if (isKioskSafePath(pathname, search)) return <>{children}</>
  return <Navigate to={{ pathname: NAV_BY_ID[kiosk.pages[0]].path, search }} replace />
}

function AppShellInner() {
  const { mode, kiosk } = useViewport()
  const { pathname } = useLocation()
  // Layout-route `useParams()` sees the child route's params (react-router
  // shares one params object across a matched branch) — the same read
  // `useOpenItem` makes from `PageHost`/`PromptDock`, which are mounted the
  // same way.
  const openItem = useOpenItem()
  const drawer = useDrawerName()
  useAssistantNoticeToasts(drawer === 'assistant')
  const openDrawer = useOpenDrawer()

  const def = navDefForPath(pathname)
  const region: RegionContext = {
    mode,
    hasList: def?.hasList ?? false,
    // "Is something open", not "is there an `:id`" — the archived reader has no
    // `:id` and must still take the phone's single content band.
    itemOpen: openItem !== null,
    inSessions: def?.id === 'sessions',
    reader: readerRouteForPath(pathname) !== null,
    drawer,
  }
  const shows = (r: RegionId) => REGION_VISIBILITY[r](region)

  const workspace = useSessionsWorkspace(openDrawer)
  // The hook always runs (hooks do); its QUERY is gated on the section, so
  // `/pm/map`'s 15 s poll does not fund a list column the four other sections
  // never render — nor a wall display, which `KioskPageGuard` has already
  // redirected off Roadmap and which has no `app.list` region at all. On
  // Roadmap it is the same `QK.roadmapMap` entry `RoadmapPage` reads, so the
  // page adds no second fetch.
  const roadmap = useRoadmapWorkspace(def?.id === 'roadmap')
  // Same gate, same reason, for the Delivery column: `/pipeline/repos` is only
  // fetched where the CI scope can render. Its automation list is deliberately
  // NOT gated — that key is the Delivery nav badge's, live on every route.
  const delivery = useDeliveryWorkspace(def?.id === 'delivery')

  // Kiosk completion (shell spec §5): rotate through the configured pages,
  // keep the screen awake, hide the idle pointer. All three are gated on the
  // MODE, so a desk browser never rotates, never holds a wake lock and never
  // loses its cursor. `--scale` (below) is the fourth kiosk effect.
  const isKiosk = mode === 'kiosk'
  useAttractCycle(isKiosk, kiosk?.pages ?? [], kiosk?.cycleSeconds ?? 0)
  useWakeLock(isKiosk)
  useIdleCursor(isKiosk)

  // Kiosk enlarges the whole type scale by overriding `--scale` on `<html>`.
  // It goes on the document element rather than on the shell's root `<div>`
  // because overlays PORTAL out of that div into `#overlays` (a sibling of
  // `#root`) — a dialog or sheet scoped to the shell subtree would keep desktop
  // type while the page behind it grew. Removed on unmount so a test, or a
  // future in-app exit from kiosk, does not leave the document permanently
  // scaled.
  React.useEffect(() => {
    if (mode !== 'kiosk') return
    const root = document.documentElement
    root.style.setProperty('--scale', KIOSK_SCALE)
    // A block body, not a concise one: `removeProperty` RETURNS the old value
    // (a string), and an effect cleanup must return void.
    return () => {
      root.style.removeProperty('--scale')
    }
  }, [mode])

  // ── the app's one keydown listener ──────────────────────────────────────
  //
  // Five listeners used to do this (`useGlobalHelpKey`, `useGlobalListNav`,
  // `useInSessionKeys`, and an overflow-menu Escape in each of `SessionCard` and
  // `SessionActions`), each answering "may this key fire here?" its own way.
  // `shell/shortcuts.ts` answers it once, per row, and this is the only place
  // that asks. What stays OUT of it is component behaviour: `ui/Menu`'s roving
  // focus, `ui/Tabs`' arrows, `Composer`'s history recall, `DispatchBar`'s
  // arrows, a focused row's single-key actions. Each of those `preventDefault`s
  // the key it handles, which is precisely how it wins over this listener.
  //
  // The gesture ref, not shell state: `hasOpenAction` and the socket-detaching
  // `onDetach` belong to the session runtime, which `PageHost` mounts BELOW the
  // shell. `MainPaneSession` publishes them through `sessionGestures`; nothing
  // here re-renders when they change, because the listener reads them at
  // keydown time.
  const gestures = useSessionGestureHandle()
  const promptMenus = usePromptRowMenusHandle()
  const transcriptJump = useTranscriptJumpHandle()
  const shortcutContext = (e: KeyboardEvent): ShortcutContext => {
    const active = document.activeElement
    return {
      // `overlayIsOpen()`, not `useOverlayState()`: this runs in an event
      // handler, outside render.
      overlayOpen: overlayIsOpen(),
      hasOpenAction: gestures.current?.hasOpenAction ?? false,
      hasDeniablePermission: gestures.current?.hasDeniablePermission ?? false,
      // "A session is open" means a session's gestures are registered — not
      // that the URL has an `:id`. A route can match before the pane mounts,
      // and a detach row that fires with nothing to detach would swallow
      // Escape app-wide.
      sessionOpen: gestures.current !== null,
      sessionBusy: gestures.current?.busy ?? false,
      inSessions: region.inSessions,
      interactive: mode !== 'kiosk',
      active,
      yieldsToTextEntry: textEntryClaimsKey(e, active),
      transcriptOpen: transcriptJump.current !== null,
      transcriptSearchFocus: focusAllowsTranscriptSearch(active),
    }
  }

  // The handlers that need no key event — the ⌘K palette runs these very
  // functions as its Actions (`PaletteHost.actions`), so a palette action and
  // its shortcut cannot drift. Rows sharing an effect share the FUNCTION, which
  // is also how the palette lists ← / Esc / Ctrl+Z as one "detach".
  //
  // Two rows, one drawer: `?` yields to a focused text entry (it is a
  // character there), the ⌘/Ctrl chord does not. The guard is the difference,
  // so the registry carries two rows and they share an effect.
  const openHelp = () => openDrawer('help')
  const detach = () => gestures.current?.onDetach()
  const actionHandlers: Record<string, () => void> = {
    'app.help': openHelp,
    'app.assistant': () => openDrawer('assistant'),
    'compose.help': openHelp,
    'insession.stop': () => gestures.current?.onStop(),
    'insession.detach': detach,
    'insession.detachEsc': detach,
    'insession.forceDetach': detach,
    'insession.modeMenu': () => promptMenus.current?.openMode(),
    'insession.modelMenu': () => promptMenus.current?.openModel(),
    'insession.effortMenu': () => promptMenus.current?.openEffort(),
    'insession.denyPermission': () => gestures.current?.denyOldestPermission(),
    'insession.cycleView': () => gestures.current?.onCycleView(),
    'session.listPrev': () => workspace.stepSession('prev'),
    'session.listNext': () => workspace.stepSession('next'),
    'transcript.promptPrev': () => transcriptJump.current?.jumpPrompt('prev'),
    'transcript.promptNext': () => transcriptJump.current?.jumpPrompt('next'),
    'transcript.search': () => transcriptJump.current?.openSearch(),
  }

  // ── the ⌘K palette (D-10) ──
  //
  // Open ⇔ a context snapshot is held: the shell's context at the ⌘K keydown,
  // taken before the palette itself counts as an overlay, which is what each
  // Action's `when` is judged against — and the action handlers of that same
  // render, so the snapshot and the functions it gates cannot disagree.
  // `afterClose` runs an entry's effect once the palette has unmounted —
  // passive cleanups (the focus trap's restore) run before this component's
  // effects in the same commit — so an action that opens a menu or moves focus
  // is not undone by the restore.
  const [paletteOpen, setPaletteOpen] = React.useState<{
    context: ShortcutContext
    actions: Readonly<Record<string, () => void>>
  } | null>(null)
  const afterClose = React.useRef<(() => void) | null>(null)
  React.useEffect(() => {
    if (paletteOpen !== null || !afterClose.current) return
    const run = afterClose.current
    afterClose.current = null
    run()
  }, [paletteOpen])
  const closePalette = React.useCallback((then?: () => void) => {
    afterClose.current = then ?? null
    setPaletteOpen(null)
  }, [])

  const keyHandlers: ShortcutHandlers = {
    'app.palette': (e) => setPaletteOpen({
      // The per-KEY facts do not hold for the palette's actions, which run after it
      // closes: nothing is mid-typing, and ⌘F's focus scope is the key's alone.
      context: { ...shortcutContext(e), yieldsToTextEntry: false, transcriptSearchFocus: true },
      actions: actionHandlers,
    }),
    'compose.nav': (e) => workspace.navigateList(e.key === 'ArrowUp' ? 'up' : 'down'),
    // The row matched, so the digit is 1–9; `?? 0` only satisfies the type.
    'session.jumpN': (e) => workspace.jumpToSession((altDigit(e) ?? 0) - 1),
  }
  useShortcuts(shortcutContext, { ...actionHandlers, ...keyHandlers })

  const phone = mode === 'phone'
  const listVisible = shows('app.list')
  // Phone and tablet hand the single content band to EITHER the list or the
  // page (§4.1 "list | main"); desktop shows both. The page is hidden rather
  // than the region, so the dock inside it survives — see `PageHost`.
  const pageHidden = listVisible && mode !== 'desktop'

  // The list+main wrapper is the toaster's band: below the TopBar and banners,
  // right of the rail, left of a pushed drawer. Toasts sit in its bottom-left corner
  // and never on the chrome around it (`shell/toastInsets.ts`).
  const toastBandRef = useToastAnchor('band')

  // A repo/branch from the palette narrows the ACTIVE list, so that list has to
  // be on screen: anywhere else (another section, Archived, Background, a phone
  // with a session open) goes to it.
  const navigate = useNavigate()
  const revealActiveList = () => {
    if (!(listVisible && region.inSessions && listScopeForPath(pathname) === 'live')) navigate(SESSIONS_PATH)
  }
  // The host is MEMOIZED: the shell re-renders on every route change, list
  // poll and session frame, and a fresh host would make the open palette
  // re-build and re-prepare every entry each time. Its inputs are the open
  // snapshot and the two list-derived values the entries read; the effects that
  // need the CURRENT render's state (where the list is, what it filters) reach
  // it through `paletteFx`, assigned after every commit.
  const paletteFx = React.useRef({ workspace, revealActiveList })
  React.useEffect(() => { paletteFx.current = { workspace, revealActiveList } })
  const { paletteLive, repoFilterOptions } = workspace
  const paletteHost = React.useMemo((): PaletteHost | null => {
    if (!paletteOpen) return null
    const offered = new Set(repoFilterOptions.map((o) => o.value))
    return {
      context: paletteOpen.context,
      actions: paletteOpen.actions,
      live: paletteLive,
      openSession: (id, scope) => paletteFx.current.workspace.openFromPalette(id, scope),
      openArchived: (id) => paletteFx.current.workspace.openArchived(id),
      newSession: () => paletteFx.current.workspace.newSession(),
      newSessionFromPreset: (id) => paletteFx.current.workspace.newSessionFromPreset(id),
      startOnBranch: (repo, branch) => paletteFx.current.workspace.startOnBranch(repo, branch),
      navigate,
      canFilterRepo: (repo) => offered.has(repo),
      filterRepo: (repo) => {
        paletteFx.current.workspace.filterRepo(repo)
        paletteFx.current.revealActiveList()
      },
      close: closePalette,
    }
  }, [paletteOpen, paletteLive, repoFilterOptions, navigate, closePalette])

  return (
    // The list ORDER, for the open session's ‹ › chevrons — the same order
    // Alt+[ / Alt+] walk above (`shell/sessionListNav`).
    <SessionListNavProvider orderedIds={workspace.orderedIds} onOpen={workspace.openFromList}>
      <div className="flex-1 min-h-0 flex flex-col overflow-hidden bg-canvas text-ink">
        {inNativeApp() && (
          <React.Suspense fallback={null}>
            <NativeHost
              onShareToNewSession={(text, attachments) => workspace.newSessionWith({ kind: 'share', text, attachments })}
            />
          </React.Suspense>
        )}
        {shows('app.banners') && (
          <BannerStack items={bannersForMode(workspace.banners, mode)} className="shrink-0 px-2 pt-2" />
        )}
        {shows('app.rail') && phone && <TopBar />}

        <div className="flex min-h-0 flex-1">
          {shows('app.rail') && !phone && <NavRail />}

          {/* Desktop is master-detail: the list sits BESIDE the page. Everywhere
              else the band is a column, so the list stacks above the dock — which
              lives inside `app.main` and must stay under the content, never
              beside it. */}
          <div
            ref={toastBandRef}
            className={cn(
              'flex min-w-0 min-h-0 flex-1',
              mode === 'desktop' ? 'flex-row' : 'flex-col',
            )}
          >
            {listVisible && (
              <ContextList
                pageHidden={pageHidden}
                column={listColumnFor(def?.id, {
                  sessions: workspace.list, roadmap: roadmap.list, delivery: delivery.list,
                })}
              />
            )}
            <PageHost
              pageHidden={pageHidden}
              dock={shows('app.dock') ? <PromptDock {...workspace.dock} /> : undefined}
            />
          </div>

          {/* At ≥1280 this is an inline column beside the page; below it, an
              overlay `Sheet` that portals out of the layout entirely. `DrawerHost`
              owns that switch (`useViewport().drawerPushes`), so the shell places
              it in the band either way. */}
          {shows('app.drawer') && <DrawerHost />}
        </div>

        {shows('app.rail') && phone && <NavBar />}

        {shows('app.overlays') && <Overlays palette={paletteHost} />}
        {workspace.dialogs}
        {/* Renders nothing. It sits inside the shell rather than in `main.tsx`
            because a field vitals sample is attributed to a route and a width
            tier, and both of those are router/`useViewport` state that only
            exists below here (#1411). Not in the region matrix: it has no
            geometry, and a kiosk display is the load least worth going
            unmeasured. */}
        <WebVitalsCollector />
      </div>
    </SessionListNavProvider>
  )
}

/**
 * The Sessions workspace's state and handlers — the half of the old shells that
 * was not layout.
 *
 * It is a hook rather than inline state so `AppShellInner` reads as the layout
 * it is. Nothing here is mode-aware: what the shell shows is the matrix's job,
 * and a second opinion about it in here is exactly the split that let the two
 * old shells drift.
 */
function useSessionsWorkspace(openDrawer: (name: DrawerName) => void) {
  const navigate = useNavigate()
  // Scope is the ROUTE (D1). Derived ONCE, here, through the one function that
  // knows the archived paths — never re-tested inside the column or the segment.
  const { pathname } = useLocation()
  const { data: sessions = [], isLoading: sessionsLoading } = useSessions()
  const { data: accounts = [] } = useAccounts()
  const { data: config } = useConfig()

  // Publish the dictation-engine capability for useDictationField (see lib/sttCapability.ts).
  React.useEffect(() => { setServerSttEnabled(!!config?.sttEnabled) }, [config?.sttEnabled])

  // `sessionsLoading` is passed, not inferred from `sessions.length`: an empty
  // array means "none" and "not loaded yet" alike, and only the first may
  // sanitize a stored project filter away.
  const list = useSessionListState(sessions, { sessionsLoading })
  const openSessionId = useOpenSessionId()

  const closeSession = useCloseSession()
  const renameSession = useRenameSession()
  const permanentDelete = usePermanentDeleteSession()
  const sendPrompt = useSendPrompt()

  const [listMode, setListMode] = React.useState(false)
  const [promptFocusKey, setPromptFocusKey] = React.useState(0)
  // ⌘K's "New session from preset" (D-14) / "New session on repo@branch" (D-19):
  // parked here until the dock's bar takes it.
  const [dispatchRequest, setDispatchRequest] = React.useState<DispatchRequest | null>(null)
  const [renameTarget, setRenameTarget] = React.useState<{ id: string; name: string } | null>(null)
  const [deleteTarget, setDeleteTarget] = React.useState<{ id: string; name: string } | null>(null)
  // `undefined` = no banner; `null` = limited with no known reset time.
  const [allLimitedReset, setAllLimitedReset] = React.useState<string | null | undefined>(undefined)

  // The all-limited banner's ways out, ported from the two old shells (each
  // carried its own copy; this is the surviving one). Task 17 moved the state
  // here but not these rules, so without them the banner could only be dismissed
  // by hand.
  //
  // 1. An account became selectable again — a non-null `rank` means the ranker
  //    would pick it, so the banner is stale. A STANDING condition: while it
  //    holds, the banner may not come back.
  if (allLimitedReset !== undefined && accounts.some((a) => a.rank !== null)) {
    setAllLimitedReset(undefined)
  }
  // There used to be a second rule here: opening the New Session dialog cleared
  // the banner, on the reading that the user was already acting on it. It went
  // with the dialog. It is deliberately NOT re-pointed at the DispatchBar's
  // submit, because that submit is what RAISES the banner — the 409 arrives from
  // the same interaction, so the banner would be set and cleared in one commit
  // and the user would never learn why nothing started. That hazard is the same
  // one the dialog version had to be written as an edge to avoid.
  //
  // 2. The reset time passed. `setTimeout` rather than a render-time compare so
  //    `Date.now()` is not read during render (react-hooks/purity).
  React.useEffect(() => {
    if (allLimitedReset === undefined || allLimitedReset === null) return
    const id = setTimeout(
      () => setAllLimitedReset(undefined),
      Math.max(0, new Date(allLimitedReset).getTime() - Date.now()),
    )
    return () => clearTimeout(id)
  }, [allLimitedReset])

  const banners = useAppBanners({
    allLimitedReset,
    onDismissAllLimited: () => setAllLimitedReset(undefined),
  })

  const { orderedSessions, allOrderedSessions } = list.ordering

  // Scope, derived exactly once — `listProps.scope`, the dock's `drivesList`
  // and every navigation below must never disagree about which part of the
  // list is on screen.
  const scope = listScopeForPath(pathname)

  /**
   * Where the detail view goes when the OPEN session leaves the live list
   * (§4.4). `replace`, because the session that is gone is not a place Back
   * should return to.
   *
   * `list.ordering` is the ACTIVE scope's; the Background scope's ordering is
   * its body's own and the shell does not hold it, so a background close lands
   * on the background list rather than on an Active neighbour the user was not
   * looking at. (Closing from inside the pane goes through `useArchiveAdvance`,
   * which does compute the in-scope neighbour.)
   */
  const advanceFrom = React.useCallback(
    (removedId: string) => {
      if (removedId !== openSessionId) return
      if (scope === 'background') {
        navigate(BACKGROUND_PATH, { replace: true })
        return
      }
      const next = nextSessionAfterClose(
        orderedSessions.map((s) => s.id),
        allOrderedSessions.map((s) => s.id),
        removedId,
      )
      navigate(next ? sessionPath(next) : SESSIONS_PATH, { replace: true })
    },
    [openSessionId, scope, orderedSessions, allOrderedSessions, navigate],
  )

  /**
   * Open `id` the way a list row click does: the pending-id guard (an optimistic
   * placeholder has no server session to attach to), then `sessionPath`.
   */
  const openIn = React.useCallback(
    (id: string, inScope: ListScope) => { if (!isPendingSessionId(id)) navigate(sessionPath(id, inScope)) },
    [navigate],
  )

  // Alt+[ / Alt+] / Alt+1–9 and the session header's chevrons walk THIS list —
  // `orderedSessions`, the Active scope's rendered order, filters and search
  // applied. It is the Active scope's whole list, so it opens in the Active
  // scope whichever scope the user is looking at.
  const orderedIds = React.useMemo(() => orderedSessions.map((s) => s.id), [orderedSessions])
  const openFromList = React.useCallback((id: string) => openIn(id, 'live'), [openIn])
  // Where the last Alt+[ / Alt+] went, until the route catches up. The keydown
  // handlers see `openSessionId` only after the navigation commits, and opening
  // a session renders its whole transcript first — so a second press (or key
  // auto-repeat) inside that window would step from the OLD session and land
  // on the same one again. Cleared once the open session actually changes.
  const steppedToRef = React.useRef<string | null>(null)
  React.useEffect(() => { steppedToRef.current = null }, [openSessionId])
  const stepSession = (dir: 'prev' | 'next') => {
    const id = stepSessionId(orderedIds, steppedToRef.current ?? openSessionId, dir)
    if (!id) return
    steppedToRef.current = id
    openFromList(id)
  }
  const jumpToSession = (index: number) => {
    const s = orderedSessions[index]
    if (!s) return
    // The prompt's cursor follows the jump, as it did when the dock owned Alt+digit.
    list.nav.highlightSession(s.id)
    // A step pressed before this navigation commits steps on from here.
    steppedToRef.current = s.id
    openFromList(s.id)
  }

  // The palette's view of the same state: every live session with the scope its
  // list opens it in, and the list's own open / new / filter paths.
  const paletteLive = React.useMemo(
    () => [
      ...list.sessions.map((session) => ({ session, scope: 'live' as const })),
      ...list.background.map((session) => ({ session, scope: 'background' as const })),
    ],
    [list.sessions, list.background],
  )
  const openArchived = (id: string) => navigate(archivedSessionPath(id))
  const newSession = () => navigate(SESSIONS_PATH)
  /** New session, with the dispatch bar's preset or branch chip already set. */
  const newSessionWith = (request: DispatchRequest) => {
    setDispatchRequest(request)
    navigate(SESSIONS_PATH)
  }
  const newSessionFromPreset = (id: string) => newSessionWith({ kind: 'preset', id })
  const startOnBranch = (repo: string, branch: string) => newSessionWith({ kind: 'branch', repo, branch })
  /**
   * The list's Project filter, for a repo it offers (DEC-8) — the palette only
   * routes here when it does, and drills in its own query otherwise. From
   * `NO_FILTERS`: no Status / Environment narrowing left over from before may
   * hide the repo's sessions, and the search is cleared for the same reason.
   */
  const filterRepo = (repo: string) => {
    list.setFilters({ ...NO_FILTERS, project: repo })
    list.search.setQuery('')
  }
  /**
   * The palette's open path: the list's own (`openIn`), except that a live
   * session the list currently hides is revealed first — its filters or search
   * are cleared, and its group is expanded if collapsed. Otherwise the session
   * opens beside a list that does not contain it, and the ‹ › chevrons and
   * Alt+[ ] have no place to step from. A pre-spawn session (queued, pending
   * approval) is exempt: it is never in the ordered list, and its own section
   * shows it whatever the filters say. So is a snoozed one (SnoozedSection).
   */
  const openFromPalette = (id: string, inScope: 'live' | 'background') => {
    const session = list.sessions.find((s) => s.id === id)
    if (inScope === 'live' && session && !isPreSpawnStatus(session.status) && !isSnoozed(session) && !orderedIds.includes(id)) {
      if (isFiltered(list.filters) || list.search.query !== '') {
        list.setFilters(NO_FILTERS)
        list.search.setQuery('')
      }
      // From the ordering config, not `list.ordering.groups`: those are built
      // from the filtered list, which may not hold the session yet.
      list.ordering.expandGroup(groupKeyOf(session, list.ordering.groupBy, LIVE_SPEC.config))
    }
    openIn(id, inScope)
  }

  const nameOf = (id: string) => displayNameOf(sessions.find((s) => s.id === id) ?? { id })

  const listProps: SessionListColumnProps = {
    scope,
    state: list,
    accounts,
    isLoading: sessionsLoading,
    selectedId: openSessionId,
    newSelected: openSessionId === null,
    adoptionEnabled: config?.adoptionEnabled,
    listMode,
    onNew: newSession,
    // Same rule as the dock's `openSession` (one predicate, two entry points —
    // exactly as `Dashboard` and `DesktopShell` each guarded their own): an
    // optimistic placeholder has no server session, so a click on one must not
    // navigate to an id the daemon has never heard of.
    // Opened INSIDE the scope it was clicked in: a background row opens under
    // `/sessions/background/:id`, so the column stays in Background with the
    // row highlighted instead of flipping to Active around an absent session.
    onOpen: (id) => openIn(id, scope),
    onRename: (id) => setRenameTarget({ id, name: nameOf(id) }),
    onClose: (id) => {
      closeSession.mutate(id)
      advanceFrom(id)
    },
    // Permanent delete is destructive, so it goes through a confirm dialog and
    // the mutation runs only on confirm — both old shells did the same.
    onDelete: (id) => setDeleteTarget({ id, name: nameOf(id) }),
    onQuickResume: (id, text, replySource) => sendPrompt.mutate({ id, text: text || 'continue', replySource: replySource ?? 'suggested' }),
    // Archived scope: opening a row is a READ, so it goes to the runtime-less
    // transcript route (its param is `archivedId`, which is what keeps
    // `PageHost` from mounting a session runtime over a dead session).
    onReviewSession: openArchived,
    onExitList: () => {
      setListMode(false)
      setPromptFocusKey((n) => n + 1)
    },
  }

  const dockProps = {
    list,
    accounts,
    onEnterList: () => setListMode(true),
    onShowHelp: () => openDrawer('help'),
    onAllLimited: (earliestReset: string | null) => setAllLimitedReset(earliestReset),
    autoFocusKey: promptFocusKey,
    dispatchRequest,
    onDispatchRequestHandled: () => setDispatchRequest(null),
    // Only the Active scope's list is the one `list.nav` walks: Archived renders
    // `ArchivedScopeBody`, and Background has its own pipeline the shell does
    // not hold — the dock must not pretend it owns `#session-listbox` in either.
    // See `DispatchBar`'s `drivesList` doc.
    drivesList: scope === 'live',
  }

  const dialogs = (
    <>
      {renameTarget && (
        <RenameDialog
          sessionId={renameTarget.id}
          currentName={renameTarget.name}
          onClose={() => setRenameTarget(null)}
          isPending={renameSession.isPending}
          onSubmit={(id, name) =>
            renameSession.mutate({ id, name }, { onSuccess: () => setRenameTarget(null) })
          }
        />
      )}
      {deleteTarget && (
        <PermanentDeleteDialog
          names={[deleteTarget.name]}
          onClose={() => setDeleteTarget(null)}
          isPending={permanentDelete.isPending}
          onConfirm={() => {
            const { id } = deleteTarget
            permanentDelete.mutate(id, {
              onSuccess: () => {
                setDeleteTarget(null)
                advanceFrom(id)
              },
              onError: () => setDeleteTarget(null),
            })
          }}
        />
      )}
    </>
  )

  return {
    banners, list: listProps, dock: dockProps, dialogs, navigateList: list.nav.navigate,
    orderedIds, openFromList, stepSession, jumpToSession,
    openArchived, newSession, newSessionWith, newSessionFromPreset, startOnBranch, filterRepo, openFromPalette, paletteLive,
    repoFilterOptions: list.filterOptions.project,
  }
}
