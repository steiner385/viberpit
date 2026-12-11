# Notification Bell + History Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace always-visible top-right toasts with a bell + history; only errors and actionable outcomes show a brief bottom-left pill.

**Architecture:** One facade `web/src/shell/notify.ts` routes every notification into a client-side history store (`notifyStore.ts`) and, for errors/actions, a sonner pill. A bell `NavItem` opens the history as a `?drawer=notifications` body. `toastInsets.ts` is reshaped from "clear headers below the top" to "stay above the dock / list footer at the bottom-left".

**Tech Stack:** React 19 + TS, sonner 2 (pill renderer only), vitest + Testing Library, Playwright e2e.

**Spec:** `docs/superpowers/specs/2026-12-11-notification-bell-design.md`

## Global Constraints

- Only `web/src/shell/notify.ts` and `web/src/shell/AppToaster.tsx` may import `sonner` (enforced by ESLint in Task 6). Tests mock `@/shell/notify`, never `sonner`.
- Routing: `showPill = kind === 'error' || action != null || pill === true`. Every call is recorded in history.
- History cap **50**, newest first, persisted to `localStorage`; action callbacks are never persisted.
- Pill: one line (title + optional action + ×), max width ~360px, timeout **8000 ms**, pause on hover (sonner default), at most **3** visible (`visibleToasts={3}`, `expand={false}`).
- No call-site `duration: Infinity`. The only no-timeout pill is an error pill while no bell is mounted, decided inside `notify.ts`.
- Desktop pills: bottom-left, above the dock/list footer. Phone (`max-width: 600px`): top strip under the TopBar.
- Seen: opening the history marks all seen; × on a pill marks that entry seen; auto-close does not. The bell shows `attention` while any unseen error exists.
- `id`: keyed upsert (replace, move to top, reset `seen`).
- `AppToaster` stays mounted outside `ErrorBoundary` and the router.
- Gates before every commit touching `web/`: `(cd web && npm run typecheck && npm run lint && npm run test && npm run build && npm run budget)`. Run the FULL `npm run test`. Never a bare `cd web`.

## Review Focus

1. Clicking Undo twice (pill, then history; or double-click) — the action fires once; the second click is inert ("Done"). Test in Task 1.
2. Reload with entries that had actions — entries render with text, no action button, no crash. Test in Task 1 (store hydration) and Task 3 (sheet render).
3. Kiosk / crashed shell (no bell mounted) — an error pill stays until ×. Test in Task 1.
4. A failing mutation that retries (same key) — one history entry, not N. Test in Task 4.
5. Corrupt or unavailable `localStorage` (bad JSON, quota/SecurityError on write) — store starts empty and keeps working in memory. Test in Task 1.

---

### Task 1: notify facade + history store

**Files:**
- Create: `web/src/shell/notifyStore.ts`, `web/src/shell/notify.ts`
- Test: `web/src/shell/notifyStore.test.ts`, `web/src/shell/notify.test.ts`

**Interfaces:**
- Produces:
  ```ts
  // notifyStore.ts
  export type NotifyKind = 'success' | 'info' | 'warning' | 'error'
  export interface NotifyAction { label: string; onClick: () => void | Promise<void> }
  export interface NotifyEntry {
    id: string; kind: NotifyKind; title: string
    description?: React.ReactNode   // live only (not persisted unless string)
    historyText?: string            // persisted text form
    action?: NotifyAction           // live only
    actionLabel?: string            // persisted; button shown only if `action` live
    actionDone?: boolean
    at: number                      // epoch ms
    seen: boolean
  }
  export const NOTIFY_HISTORY_CAP = 50
  export const NOTIFY_STORAGE_KEY = 'viberpit.notifications.v1'
  export function upsertEntry(e: Omit<NotifyEntry, 'seen' | 'at'> & { at?: number }): void
  export function markAllSeen(): void
  export function markSeen(id: string): void
  export function runAction(id: string): Promise<void>   // consumes; no-op if done or not live
  export function clearAll(): void
  export function useNotifyEntries(): readonly NotifyEntry[]
  export function useUnseenSummary(): { count: number; hasError: boolean }
  export function registerBell(): () => void             // ref-counted
  export function isBellMounted(): boolean
  export function __resetNotifyStoreForTests(opts?: { rehydrate?: boolean }): void  // rehydrate: re-read localStorage
  // notify.ts
  export interface NotifyOptions { description?: React.ReactNode; historyText?: string; action?: NotifyAction; id?: string; pill?: boolean }
  export const PILL_DURATION_MS = 8000
  export function shouldPill(kind: NotifyKind, opts?: NotifyOptions): boolean
  export const notify: ((title: string, opts?: NotifyOptions) => string) & {
    success(t: string, o?: NotifyOptions): string; info(...): string; warning(...): string; error(...): string
    dismiss(id?: string): void
  }   // returns the entry id
  ```

- [ ] **Step 1: Write failing store tests** (`notifyStore.test.ts`, use `renderHook` for hooks, `__resetNotifyStoreForTests` + `localStorage.clear()` in `beforeEach`):
  - `caps history at 50, newest first` — 51 upserts → length 50, `[0].title === 'n50'`.
  - `upsert with existing id replaces, moves to top, resets seen`.
  - `runAction fires once then marks actionDone` — `onClick` spy called 1× after two `runAction` calls; `entry.actionDone === true`.
  - `runAction reports a failing action via an error entry` — action rejects → a new entry with `kind: 'error'` exists.
  - `persists without callbacks or ReactNode descriptions` — after upsert with `action` and JSX `description` + `historyText: 'refs'`, parsed `localStorage[NOTIFY_STORAGE_KEY]` has `actionLabel`, `historyText`, no `action`, no `description`.
  - `hydrates text-only entries` — seed storage, reset module state via `__resetNotifyStoreForTests({ rehydrate: true })`, entries have no `action`.
  - `survives corrupt storage` — storage `'{not json'` → entries `[]`; `setItem` throwing → upsert still visible in memory.
  - `unseen summary` — error unseen → `{count:1, hasError:true}`; after `markAllSeen` → `{0,false}`; `markSeen(id)` affects only that entry.
  - `bell registration is ref-counted` — two `registerBell()`, one unregister → still mounted.
- [ ] **Step 2:** `(cd web && npx vitest run src/shell/notifyStore.test.ts)` → FAIL (module missing).
- [ ] **Step 3:** Implement `notifyStore.ts` as a module-level store read through `React.useSyncExternalStore`. Storage reads/writes wrapped in try/catch.
- [ ] **Step 4: Write failing facade tests** (`notify.test.ts`, `vi.mock('sonner')`):
  - `shouldPill` table: success/info/warning → false; error → true; any kind + `action` → true; `pill: true` → true.
  - `notify.success records but does not call toast`.
  - `notify.error calls toast.error with duration 8000 when a bell is mounted` and `duration: Infinity when no bell is mounted`.
  - `action pill: clicking the sonner action calls runAction` (invoke the `action.onClick` passed to sonner; spy called once even if invoked twice).
  - `onDismiss marks the entry seen; onAutoClose does not`.
  - `id is passed to sonner and to the store` (same id string).
  - The pill never receives `description` (one-line rule).
- [ ] **Step 5:** `(cd web && npx vitest run src/shell/notify.test.ts)` → FAIL.
- [ ] **Step 6:** Implement `notify.ts`: generate id (`crypto.randomUUID()` fallback counter) when absent; `upsertEntry`; if `shouldPill`, call `toast[kind]` (plain `toast` for info) with `{ id, duration, closeButton: true, action, onDismiss, onAutoClose }`.
- [ ] **Step 7:** Both test files PASS.
- [ ] **Step 8: Commit** `feat(web): notify facade and notification history store`.

### Task 2: Pill surface — AppToaster + bottom-left insets

**Files:**
- Modify: `web/src/shell/AppToaster.tsx`, `web/src/shell/toastInsets.ts`, `web/src/shell/AppShell.tsx` (band ref stays), `web/src/features/sessions/SessionListColumn.tsx`, `web/src/features/sessions/SessionHeader.tsx`, `web/src/ui/PageHeader.tsx`, `web/src/shell/regions/PromptDock.tsx`
- Test: `web/src/shell/toastInsets.test.tsx`, `web/src/shell/AppToaster.test.tsx`

**Interfaces:**
- Produces:
  ```ts
  export type ToastAnchorRole = 'band' | 'bottom'          // 'clear' deleted
  export const TOAST_INSET_VARS = { top, left, right, bottom }   // --toast-inset-*
  export interface ToastInsets { top: number; left: number; right: number; bottom: number }
  export const PILL_COLUMN_PX = 400
  export function computeToastInsets(band: DOMRect | null, bottoms: readonly DOMRect[], viewportWidth: number, viewportHeight: number): ToastInsets | null
  ```
  `bottom` = `viewportHeight − min(top)` over laid-out (`height > 0`) bottom anchors that horizontally overlap `[band.left, band.left + PILL_COLUMN_PX]`; else `viewportHeight − band.bottom`.

- [ ] **Step 1: Failing tests** in `toastInsets.test.tsx` (replace the `clear` cases):
  - `bottom clears the dock when it overlaps the pill column` — band {0..1000 × 0..800}, dock rect top 700 left 0 → `bottom === 100`.
  - `a dock right of the pill column is ignored` — dock left 500 → `bottom === 0` (band.bottom 800 = viewport 800).
  - `the highest overlapping bottom anchor wins` — list footer top 740 + dock top 700 → `bottom === 100`.
  - `zero-height anchors are ignored`.
  - `no band → null`; `unregister of all anchors removes all four variables`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement; delete every `useToastAnchor('clear')` (SessionHeader, SessionListColumn scope switch, PageHeader). Register `useToastAnchor('bottom')` on `PromptDock`'s `data-region="app.dock"` element and on the `SessionListColumn` footer containing "New Session".
- [ ] **Step 4: Failing tests** in `AppToaster.test.tsx` (replace the `top-right` assertion):
  - desktop (`matchMedia('(max-width: 600px)')` false): `position === 'bottom-left'`, `offset.left` contains `var(--toast-inset-left`, `offset.bottom` contains `var(--toast-inset-bottom`, `visibleToasts === 3`, `expand === false`.
  - phone (matches): `position === 'top-center'`, `mobileOffset.top` contains `var(--toast-inset-top`.
- [ ] **Step 5:** Run → FAIL. **Step 6:** Implement: a `useMediaQuery('(max-width: 600px)')` local to `AppToaster` (it is outside the shell; don't depend on shell context). Keep the `env(safe-area-inset-*)` fallbacks so a crashed shell still shows pills at the viewport edge. Max width via `toastOptions.style`/className, ~360px.
- [ ] **Step 7:** Tests PASS; full web gates green.
- [ ] **Step 8: Commit** `feat(web): pills sit bottom-left above the dock, never over headers`.

### Task 3: Bell + history drawer

**Files:**
- Create: `web/src/shell/regions/NotificationsSheet.tsx`, `web/src/shell/regions/NotificationsBell.tsx`
- Modify: `web/src/shell/drawerParam.ts` (`DRAWER_NAMES` += `'notifications'`), `web/src/shell/regions/DrawerHost.tsx` (entry `notifications: { title: 'Notifications', content: <NotificationsSheet /> }`), `web/src/shell/regions/GlobalActions.tsx`, `web/src/shell/regions/TopBar.tsx`
- Test: `web/src/shell/regions/NotificationsSheet.test.tsx`, `web/src/shell/regions/NotificationsBell.test.tsx`; update any test enumerating `DRAWER_NAMES` / GlobalActions items / TopBar buttons.

**Interfaces:**
- Consumes: Task 1 store (`useNotifyEntries`, `useUnseenSummary`, `markAllSeen`, `runAction`, `clearAll`, `registerBell`).
- Produces: `NotificationsBell({ showLabel?: boolean })` — a `NavItem` with `icon={Bell}`, `label="Notifications"`, `count={summary.count}`, `attention={summary.hasError}`, `onClick={() => openDrawer('notifications')}`; registers the bell on mount.

The history opens as a drawer (not a popover) — the spec leaves the panel's form to the builder, and a popover anchored inside the phone More sheet stacks under it (see `GlobalActions` note).

- [ ] **Step 1: Failing tests:**
  - Bell: `shows the unseen count`, `attention only when an unseen error exists`, `registers as the mounted bell` (`isBellMounted()` true while rendered, false after unmount), `click opens ?drawer=notifications`.
  - Sheet: `marks all seen on mount`; `lists newest first with kind icon, title, description (or historyText), relative time`; `action button runs once then reads "Done"`; `hydrated entry shows actionLabel text but no button`; `Clear all empties the list`; `empty state text "No notifications yet"`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement; render `NotificationsBell` in `GlobalActions` (before Assistant) and in `TopBar` (before Assistant). Relative time: reuse an existing formatter (grep `web/src/lib` for a relative-time helper before writing one).
- [ ] **Step 4:** Tests PASS; full web gates green.
- [ ] **Step 5: Commit** `feat(web): notifications bell and history drawer`.

### Task 4: Migrate `api/` and `shell/` call sites

**Files:** every non-test file under `web/src/api/` and `web/src/shell/` matching `grep -l "from 'sonner'"` except `AppToaster.tsx`/`notify.ts` (today: `api/hooks.ts`, `api/assistant.ts`, `api/queryClient.ts`, `shell/sessionGestures.tsx`, one in `shell/regions/`), plus their tests (`api/*.test.tsx`, `api/__tests__/*`, `shell/*.test.tsx` that mock `sonner`).

- [ ] **Step 1:** Update tests to `vi.mock('@/shell/notify', ...)` and assert on `notify.*`. Add `queryClient.test.ts` → `handleMutationError passes id "mutation:<JSON mutationKey>" when the mutation has a key, none otherwise` (Review Focus 4).
- [ ] **Step 2:** Run → FAIL. **Step 3:** Replace `toast.X(` with `notify.X(`; delete every `duration: Infinity` (the archive Undo toasts in `hooks.ts`). `handleMutationError` passes `id` per the test.
- [ ] **Step 4:** Full web gates green. **Step 5: Commit** `refactor(web): api and shell notify through the facade`.

### Task 5: Migrate `features/sessions/`

**Files:** every non-test file under `web/src/features/sessions/` importing `sonner` (15 today), and the 12 session tests that mock it.

- [ ] **Step 1:** Update tests to mock `@/shell/notify`. For `DiscardWorktreeDialog`: assert the success and failure notifications pass `pill: true` and a `historyText` containing the refs and the restore command; no `duration` option.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Migrate; plain `toast(...)` calls → pick `success`/`info`/`error` by meaning.
- [ ] **Step 4:** Full web gates green. **Step 5: Commit** `refactor(web): session features notify through the facade`.

### Task 6: Migrate the rest, lock it with lint, fix e2e

**Files:** remaining importers (`features/assistant`, `features/delivery`, `features/roadmap`, `features/settings`, `native/`, and any other `grep -rl "from 'sonner'" web/src`), their tests (incl. `features/palette`, `projects/__tests__`, `__tests__/screen-reader`, `native/ShareHost.test.tsx`); `web/eslint.config.js`; `web/e2e/parity-leftovers.spec.ts`, `web/e2e/d21-followups.spec.ts`, `web/e2e/mcp-tools.spec.ts`.

- [ ] **Step 1:** Add to `eslint.config.js` a block for `src/**/*.{ts,tsx}` with `ignores: ['src/shell/notify.ts', 'src/shell/AppToaster.tsx', 'src/shell/notify.test.ts']` and `'no-restricted-imports': ['error', { paths: [{ name: 'sonner', message: "Use notify from '@/shell/notify' — see docs/superpowers/specs/2026-12-11-notification-bell-design.md" }] }]`.
- [ ] **Step 2:** `(cd web && npm run lint)` → FAIL listing the remaining importers (proves the rule bites).
- [ ] **Step 3:** Migrate them and their tests.
- [ ] **Step 4:** e2e: `parity-leftovers` Discard test still finds the pill text; also assert it appears under the bell's drawer. `d21-followups` "no error toast" keeps `[data-sonner-toast]` count 0. Check `mcp-tools` still passes. Run `(cd web && npx playwright test e2e/parity-leftovers.spec.ts e2e/d21-followups.spec.ts e2e/mcp-tools.spec.ts)` → PASS (build to a temp outDir first if the preview needs a dist).
- [ ] **Step 5:** `grep -rn "from 'sonner'" web/src` → only `notify.ts`, `AppToaster.tsx`, `notify.test.ts`. `grep -rn "duration: Infinity" web/src` → only inside `notify.ts`. Full web gates green.
- [ ] **Step 6: Commit** `refactor(web): every notification goes through notify; lint forbids sonner`.
