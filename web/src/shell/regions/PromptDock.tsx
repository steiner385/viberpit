import { useCallback, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { notify } from '@/shell/notify'
import { DispatchBar, type DispatchRequest } from '@/features/sessions/list/DispatchBar'
import { DispatchError } from '@/features/sessions/list/dispatchError'
import { SessionComposer } from '@/features/sessions/composer/SessionComposer'
import { useSessionRuntimeContext } from '@/features/sessions/SessionRuntimeProvider'
import { useForkCommand } from '@/features/sessions/fork/useForkFrom'
import { useRewindCommand } from '@/features/sessions/rewind/useRewindCommand'
import { useBtwCommand } from '@/features/assistant/useBtwCommand'
import { useFastCommand } from '@/features/sessions/composer/useFastCommand'
import {
  useCreateSession, useEngineOffers, useGithubRepos, useModels, usePresets, useRenderTemplate, useTemplates,
} from '@/api/hooks'
import { useEnabledFleetHosts } from '@/api/fleet'
import { DEFAULT_AGENT_ENGINE, type Account, type AgentEngine } from '@/api/types'
import { setLastRepo } from '@/lib/lastRepo'
import { isPendingSessionId } from '@/lib/pendingSessions'
import { NAV_BY_ID } from '@/shell/navDefs'
import { useOpenSessionId } from '@/shell/openSessionId'
import { useComposerAttachRegistration, usePromptRowMenusRegistration } from '@/shell/sessionGestures'
import { useToastAnchor } from '@/shell/toastInsets'
import { sessionOpenState } from '@/session/sessionNavState'
import type { SessionListState } from '@/features/sessions/useSessionListState'
import { createSessionFailureMessage, describeCreateSessionFailure } from '@/features/sessions/createSessionFailure'

export interface PromptDockProps {
  /**
   * The Sessions list state, owned by the shell and shared with `ContextList`.
   *
   * ONE cursor: ↑/↓ and ←/→ typed at the prompt move the same
   * highlight the list column renders its selection from. Both old shells wired
   * their prompt bar and their list to a single `useListNavigation`; a second
   * handle here would put the two regions permanently out of step.
   */
  list: SessionListState
  /** Accounts offered in the Account dropdown; the shell already holds them for
   *  the list column, so they arrive as a prop rather than a second query. */
  accounts?: Account[]
  /** Tab on an empty prompt — the shell owns `listMode`; `ContextList` reads it. */
  onEnterList: () => void
  /** `?` on an empty prompt — the shell owns the shortcuts sheet. */
  onShowHelp: () => void
  /**
   * A `409` saying every account is rate-limited, with the earliest reset (or
   * null when the daemon did not say). The shell owns that state — it feeds
   * `useAppBanners({ allLimitedReset })` — so the dock reports rather than
   * renders.
   */
  onAllLimited: (earliestReset: string | null) => void
  /** Bumped by the shell to pull focus back to the prompt (e.g. after detach). */
  autoFocusKey?: unknown
  /**
   * Whether the Sessions list column on screen is the live scope this dock's
   * cursor drives. False in the archived scope, where `SessionListColumn`
   * renders `ArchivedScopeBody` instead of `SessionList` — see
   * `DispatchBar`'s `drivesList` doc for why the gating lives there, not here.
   * Default true (the shell passes it explicitly; see `AppShell.tsx`).
   */
  drivesList?: boolean
  /** A preset to select or a branch to start on, asked by the shell (⌘K, D-14 / D-19);
   *  a fresh object each time. */
  dispatchRequest?: DispatchRequest | null
  /** The bar took `dispatchRequest` — the shell clears it so a remount never re-applies it. */
  onDispatchRequestHandled?: () => void
}

/**
 * `app.dock` — the prompt bar at the foot of the Sessions section.
 *
 * ## One dock, two faces
 *
 * With a session open it is that session's composer; with none it is the
 * new-session dispatch bar. That was already true in both old layouts —
 * `DesktopShell`'s `bottomPrompt` (`DesktopShell.tsx:559-587`) plus its
 * `BottomComposer` context bridge (`:117-120`), and `Dashboard`'s `DispatchBar`
 * (`Dashboard.tsx:767-792`) — but as two independent copies, which is how they
 * drifted (see DEC-2 below).
 *
 * The branch is not cosmetic. `SessionComposer` reads
 * `useSessionRuntimeContext()`, which throws outside a provider, so choosing it
 * on a route with no runtime takes the whole page down. The answer therefore
 * comes from `useOpenSessionId()` — the SAME function `PageHost` gates the
 * provider on. Two derivations of "is a session open" is the one way this
 * component can fail catastrophically, so there is only one.
 *
 * ## Visibility is not the dock's business
 *
 * Nothing here reads `useViewport().mode`. Whether `app.dock` exists at all —
 * hidden in kiosk, present only in the Sessions section (DEC-10) — is the
 * shell's decision, made once in Task 16's region-visibility matrix. A local
 * `if (kiosk) return null` here would be a second owner of that rule, and the
 * two would eventually disagree.
 *
 * ## The mobile safe area
 *
 * The region adds NO bottom inset of its own. `DispatchBar` (`:285`) and
 * `Composer` (`:234`) each already set
 * `paddingBottom: calc(env(safe-area-inset-bottom) + 0.5rem)` on the surface
 * they paint, and a wrapper inset would stack on top of it — roughly 34px plus
 * 0.5rem, twice, under the input on an edge-to-edge phone. `PromptDock.test.tsx`
 * asserts the inset on the element that actually paints the bottom edge in each
 * branch, so removing it from either child fails in the region that would look
 * broken.
 *
 * ## Drafts do not survive a session switch (composer; the new-session bar persists its text, #1404)
 *
 * `app.main` is keyed on the session id (each session gets a clean reducer and
 * attach/detach cycle), so switching sessions remounts the dock and drops an
 * unsent composer draft. That is exactly what ships today — `DesktopShell` keyed
 * the entire shell on the same id — so it is carried over deliberately, not
 * inherited by accident. Preserving drafts needs a per-session store OUTSIDE the
 * keyed subtree (a `useSessionDrafts` handle held by `AppShell` and read by
 * `Composer`), which is a behaviour change to a component both old layouts still
 * ship; it is tracked as follow-up rather than smuggled into this migration.
 * `PromptDock.test.tsx` pins the current behaviour so the decision is visible.
 * Since finish-line row 6 the dock is also hidden behind a Reader page, so
 * drilling into a sub-agent (`/sessions/:id/agents/:agentId`) unmounts the
 * parent's composer and drops its draft the same way — one more case for that
 * follow-up.
 */
export function PromptDock(props: PromptDockProps) {
  const openSessionId = useOpenSessionId()
  // Toast pills sit above the dock (`shell/toastInsets.ts`).
  const dockRef = useToastAnchor('bottom')
  return (
    // `tiny:` (index.css, #3561): at 400% zoom the dock would keep ~165px and
    // leave the list 8px. Capped, it scrolls internally and stays reachable.
    // `flex-col-reverse` anchors that scroll at the BOTTOM: the prompt is the
    // bar's last row (pickers sit above it), so a top-anchored cap showed the
    // pickers and hid the textarea below the fold (short-viewport.spec.ts,
    // 852×240). Its only child, so the visual order is unchanged.
    <div ref={dockRef} data-region="app.dock" className="shrink-0 tiny:flex tiny:max-h-[34vh] tiny:flex-col-reverse tiny:overflow-y-auto">
      {openSessionId ? <LiveComposer /> : <NewSessionBar {...props} />}
    </div>
  )
}

/**
 * Context bridge — the composer is rendered inside `PageHost`'s
 * `SessionRuntimeProvider`, so it reads the runtime the transcript is already
 * driving rather than opening a second one. (Replaces `DesktopShell`'s
 * `BottomComposer`.)
 */
function LiveComposer() {
  const rt = useSessionRuntimeContext()
  // The prompt row's keyboard openers go to the shell's one dispatcher (`shell/sessionGestures`).
  const promptRowMenus = usePromptRowMenusRegistration()
  // A transcript path's "Attach as @" writes into this draft (D-7, same bridge).
  const attachRef = useComposerAttachRegistration()
  // `/fork` (D-8) is app-owned and runs here, in the browser: it needs the
  // transcript's latest reply and opens the child. Every other command goes on to
  // the session as before. `/rewind` (D-9) likewise: it opens a picker of the prompts.
  // `/btw` (D-12) opens the Assistant drawer as a side chat about this session.
  // `/fast` (D-14) posts the same toggle as the prompt row's ⚡.
  const fastOnCommand = useFastCommand(rt)
  const forkOnCommand = useForkCommand({ ...rt, onCommand: fastOnCommand })
  const btwOnCommand = useBtwCommand({ ...rt, onCommand: forkOnCommand })
  const { onCommand, element: rewindUi } = useRewindCommand({ ...rt, onCommand: btwOnCommand })
  return (
    <>
      <SessionComposer rt={{ ...rt, onCommand }} promptRowMenus={promptRowMenus} attachRef={attachRef} />
      {rewindUi}
    </>
  )
}

/**
 * The new-session half. The repo/model/host queries live here rather than in
 * `PromptDock` so they are not mounted at all while a session is open — the
 * `/fleet/hosts` poll in particular has nothing to do on a session route.
 */
function NewSessionBar({
  list,
  accounts = [],
  onEnterList,
  onShowHelp,
  onAllLimited,
  autoFocusKey,
  drivesList,
  dispatchRequest,
  onDispatchRequestHandled,
}: PromptDockProps) {
  const navigate = useNavigate()
  const reposQuery = useGithubRepos()
  // The bar owns the engine/account picks; the model list is engine- AND
  // account-scoped (Codex's comes from the account's own app-server), so the bar
  // reports its context up and the query lives here beside the other fetches.
  // While Codex has no account the query is disabled — asking is a 400, and the
  // bar renders "select an account first" instead.
  const [modelContext, setModelContext] = useState<{ engine: AgentEngine; account: string | null }>(
    { engine: DEFAULT_AGENT_ENGINE, account: null },
  )
  const { data: models = [] } = useModels(modelContext.engine, modelContext.account)
  const engines = useEngineOffers()
  // DEC-2: the Runner picker was phone-only — `Dashboard` fetched the hosts and
  // `DesktopShell.handleDispatch` had no `host` parameter at all. One dock means
  // one DispatchBar, so desktop gains it rather than mobile losing it.
  const hosts = useEnabledFleetHosts()
  const createSession = useCreateSession()
  // The + menu's Presets › and Templates › (D-14). The bar stays hook-free.
  const { data: presets = [] } = usePresets()
  const { data: templates = [] } = useTemplates()
  const { mutateAsync: renderTemplateAsync } = useRenderTemplate()
  const renderTemplate = useCallback(
    async (id: string, variables: Record<string, string>) => (await renderTemplateAsync({ id, variables })).rendered,
    [renderTemplateAsync],
  )
  const { ordering, nav } = list

  // Stable identity: it is a dependency of the bar's report effect, so a fresh
  // closure each render would re-fire it on every keystroke.
  const handleEngineContext = useCallback(
    (context: { engine: AgentEngine; account: string | null }) => {
      setModelContext((prev) =>
        prev.engine === context.engine && prev.account === context.account ? prev : context)
    },
    [],
  )

  function openSession(id: string, initialPrompt?: string) {
    // An optimistic placeholder has no session on the server yet — opening one
    // would attach a socket to an id the daemon has never heard of. Both old
    // shells guarded their own "open" entry point with this; Task 18 restored it
    // here after `KeyboardSessions.test.tsx`'s Enter case was
    // re-hosted on the shell and turned red. (Alt+1–9 is the shell's
    // `session.jumpN` now, which applies the same guard.)
    if (isPendingSessionId(id)) return
    // Path from `NAV_DEFS`, not a literal, so the dock cannot drift from the
    // route table the rest of the shell is built from.
    navigate(`${NAV_BY_ID.sessions.path}/${id}`, sessionOpenState(initialPrompt))
  }

  function handleDispatch({
    initialPrompt, repo, branch, account, model, host, attachmentIds, engine, reasoningEffort,
    autopilot, autoArchive, permissionMode, permissionProfileId,
  }: {
    initialPrompt: string
    repo: string | null
    branch: string | null
    account: string | null
    model: string | null
    host: string | null
    attachmentIds: string[]
    engine: AgentEngine
    reasoningEffort: string | null
    autopilot: boolean
    autoArchive: boolean
    permissionMode: string | null
    permissionProfileId: string | null
  }): Promise<void> {
    const repoInfo = repo ? (reposQuery.data ?? []).find((r) => r.nameWithOwner === repo) : undefined
    return new Promise((resolve, reject) => {
      createSession.mutate(
        {
          initialPrompt,
          repo: repo ?? undefined,
          // The branch chosen in the bar (⌘K, D-19); else the repo's default.
          branch: branch ?? repoInfo?.defaultBranch ?? undefined,
          account: account ?? undefined,
          model: model ?? undefined,
          host: host ?? undefined,
          attachmentIds: attachmentIds.length ? attachmentIds : undefined,
          // Sent even for the default so `useCreateSession`'s optimistic
          // placeholder carries the real engine — a Codex card must never be
          // briefly labelled Claude while the daemon spins the runtime up.
          engine,
          reasoningEffort: reasoningEffort ?? undefined,
          // Per-session opt-outs (server: `autopilot_paused` / `auto_archive_opt_out_reason`).
          autopilot,
          autoArchive,
          // A chosen preset's fields the bar has no control for (D-14); omitted
          // otherwise, so the server default applies.
          ...(permissionMode ? { permissionMode } : {}),
          ...(permissionProfileId ? { permissionProfileId } : {}),
        },
        {
          onSuccess: (session) => {
            if (repo) setLastRepo(repo)
            if (session.usageUnverified) {
              notify.warning("Couldn't verify account usage — started anyway.", { pill: true })
            }
            if (session.status === 'queued') {
              notify.info(`Queued — ${session.queueStallReason?.message ?? 'waiting for capacity. Use Start now in the queue to override.'}`)
            }
            openSession(session.id, initialPrompt)
            resolve()
          },
          // The 409 triage is DesktopShell's; `Dashboard` merely rejected, so the
          // phone layout silently swallowed "every account is limited". The union
          // keeps the richer branch — the same call the list column made in Task 9.
          //
          // The reading is `describeCreateSessionFailure`, shared with the New
          // Session dialog. "All accounts limited" also raises the shell banner,
          // but that is a bonus: `AppShell` may clear it the same render whenever
          // any account ranks, so the bar must say it itself. Everything is said
          // inline in the bar (`useCreateSession` opts out of the global toast,
          // so this IS the user's only copy of the message).
          onError: (err) => {
            const failure = describeCreateSessionFailure(err)
            if (failure.kind === 'all-limited') {
              onAllLimited(failure.earliestReset)
              reject(new DispatchError(createSessionFailureMessage(failure)))
              return
            }
            reject(new DispatchError(failure.message))
          },
        },
      )
    })
  }

  return (
    <DispatchBar
      repos={reposQuery.data ?? []}
      reposLoading={reposQuery.isLoading}
      reposError={reposQuery.isError}
      accounts={accounts}
      models={models}
      hosts={hosts}
      engines={engines}
      onDispatch={handleDispatch}
      onEngineContextChange={handleEngineContext}
      onNavigate={nav.navigate}
      onOpenHighlighted={() => {
        if (nav.highlightedSession) openSession(nav.highlightedSession.id)
      }}
      onExpandHighlighted={() => {
        if (nav.highlightedGroupKey) ordering.expandGroup(nav.highlightedGroupKey)
      }}
      onCollapseHighlighted={() => {
        if (nav.highlightedGroupKey) ordering.collapseGroup(nav.highlightedGroupKey)
      }}
      onToggleHighlighted={() => {
        if (nav.highlightedGroupKey) ordering.toggleCollapse(nav.highlightedGroupKey)
      }}
      onEnterList={() => {
        // The cursor is the dock's to seed (it owns the shared nav handle); the
        // mode flag is the shell's, because the list column renders from it.
        if (nav.highlightedIndex < 0) nav.setHighlightedIndex(0)
        onEnterList()
      }}
      onShowHelp={onShowHelp}
      onEscape={() => nav.setHighlightedIndex(-1)}
      activeDescendantId={
        nav.highlightedSession ? `row-${nav.highlightedSession.id}`
        : nav.highlightedGroupKey ? `group-header-${nav.highlightedGroupKey}`
        : undefined
      }
      activeDescendantIsHeader={!!nav.highlightedGroupKey}
      autoFocusKey={autoFocusKey}
      isPending={createSession.isPending}
      drivesList={drivesList}
      presets={presets}
      templates={templates}
      renderTemplate={renderTemplate}
      dispatchRequest={dispatchRequest}
      onDispatchRequestHandled={onDispatchRequestHandled}
    />
  )
}
