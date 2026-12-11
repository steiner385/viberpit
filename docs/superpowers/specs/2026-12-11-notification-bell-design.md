# Notification bell + history (replacing toasts) — design

Date: 2026-12-11 · Status: draft for owner approval

## Intent / why

Toasts in ViberPit feel "off". The owner's words:

- they often **block things I want to see or click**;
- they **stay until I click the ×**;
- there **seem to be too many** — "maybe that feeling goes away if they aren't as invasive".

Evidence from the current code (`web/src/shell/AppToaster.tsx`, `shell/toastInsets.ts`):

- One sonner `<Toaster>` pinned `top-right` of the content band. The top of every band is where the page
  keeps its header controls, so toasts compete with them. `SessionHeader` registers as "clear", but only its
  title row: the status row (Ready / View / Expand) and the Conversation/Changes/PR/Files tabs below it are
  covered (screenshot, 2026-12-11).
- Every Undo-bearing toast is `duration: Infinity` (`api/hooks.ts` ×3, `DiscardWorktreeDialog.tsx` ×2), citing
  WCAG 2.2.1. Archive is frequent, so these accumulate until clicked away — most of the "too many" feeling.
- ~90 call sites import `toast` from `sonner` directly: 46 `error`, 22 `success`, ~15 plain, 4 `info`,
  1 `warning`. Nothing classifies them; every kind shares one surface and one timer.

This is the third pass (#1051, #1440). Both moved the box; neither changed the model. This one changes the model.

## Goals

1. Feedback no longer covers controls or content the owner is using.
2. Nothing sits on screen until manually dismissed.
3. Most feedback (successes, info) is recorded silently and reviewable on demand.
4. Errors and Undo-able outcomes are still noticed promptly, without hunting.
5. One source of truth for "how does the app tell the user something happened".

## Non-goals

- Server-side / cross-device notification storage (approach C, rejected).
- Changing phone push notifications (`NotificationsToggle`, notification rules/channels) — separate system.
- Changing Assistant notices (`useAssistantNotices`) — server-backed, own badge, unrelated.
- Converting call sites to inline, in-place feedback. Out of scope; may follow later per surface.
- Reducing *which* events notify (the volume question). Revisit after this ships, per the owner.

## Anti-goals (failure even if it "works")

- A failure the owner never notices because it went silently into the history.
- An Undo that expires before it can be used with no other way to undo (WCAG 2.2.1).
- A pill that lands on controls again — i.e. this redesign reproducing the original complaint.
- Two parallel notification paths (some code calling `sonner` directly, some calling `notify`).

## Decisions (owner)

- **Model:** collapsed **bell + history**, not visible-by-default toasts.
- **What still interrupts:** **errors and Undo-able actions** get a brief pill; successes and info go to the
  history only.
- **Approach A:** a single `notify()` facade that every call site uses (below).

## Approaches considered

- **A. `notify()` facade, migrate every call site (chosen).** Explicit at each call site, one place to change
  policy, enforceable by lint. Cost: touching ~90 call sites and their tests.
- **B. Alias `sonner` to a wrapper.** No call-site churn, but `toast.success()` silently not toasting is
  invisible magic that misleads the next reader; and the call sites keep sonner-specific options
  (`duration: Infinity`) that no longer mean anything. Rejected.
- **C. Server-backed notification inbox.** History across devices. These events are local reactions to the
  user's own clicks in this tab; persistence beyond the browser is cost with no value. Rejected.

## Design

### 1. `web/src/shell/notify.ts` — the one entry point

```ts
notify.success(title, opts?)   // history only
notify.info(title, opts?)      // history only
notify.warning(title, opts?)   // history only, amber dot in the list
notify.error(title, opts?)     // history + pill; bell turns red until seen
notify(title, opts?)           // = info

opts: {
  description?: ReactNode        // see call 2
  historyText?: string           // persisted text form of a non-string description
  action?: { label: string; onClick: () => void }   // presence => pill (an Undo is time-relevant)
  id?: string                                       // de-dupe / replace (sonner `id` semantics)
  pill?: boolean                                    // explicit override, rare; see "Builder's calls"
}
notify.dismiss(id?)
```

Routing rule (the whole policy, in one function, unit-tested as a table):
`showPill = kind === 'error' || action != null || opts.pill === true`. Every call is also appended to the history.

Pills are rendered with sonner (kept as the renderer — no new dependency). `notify` is the only module allowed to
import `sonner`; an ESLint `no-restricted-imports` rule enforces it (exception: `notify.ts`, `AppToaster.tsx`).

### 2. History store

- Client-only store (`useSyncExternalStore`-style module store, no new dependency), capped at **50** entries,
  newest first, persisted to `localStorage` so a reload keeps recent history.
- Entry: `{ id, kind, title, description?, actionLabel?, at, seen }`. **Action callbacks are not persisted**:
  after a reload an entry keeps its text but its action button is gone (the closure cannot be serialized).
- `seen` flips when the bell panel is opened.

### 3. The bell

- A `NavItem` (existing component, already supports `count` + `attention`) labelled "Notifications":
  in `NavRail` on desktop, in `TopBar` on phone, and in `NavBar`'s More sheet when the TopBar is hidden
  (`short:hidden`), mirroring how Assistant/Help are placed today.
- Badge = number of unseen entries. **Red/attention when any unseen entry is an error**; neutral otherwise.
- Click opens a popover (desktop) / bottom sheet (phone) listing the history: icon by kind, title,
  description, relative time, and the action button when still live. "Clear all" at the top.

### 4. Pills (errors + actions)

- Compact: one line, title + optional action button + ×, max width ~360px. Description is shown in the
  history, not the pill.
- **Desktop: bottom-left of the session list column** (over its footer — the dead space by "New Session"),
  i.e. sonner `position="bottom-left"` with offsets from the band's left edge. Pages without a list column use
  the band's bottom-left. Must not overlap the composer.
- **Phone:** top strip just below the TopBar (today's mobile anchor; the bottom holds the NavBar/dock).
- Timeout **8 s**, paused on hover/focus (sonner default behaviour). Undo pills are no longer
  `duration: Infinity`: WCAG 2.2.1 is satisfied because the same action remains available from the history
  entry (while the tab lives) and, for archive, from the Archived tab.
- At most **3** pills visible; older ones collapse (sonner `visibleToasts={3}`, `expand={false}`).

### 5. Removal

Per the repo's no-dead-code norm, in the same change: drop every call-site `duration: Infinity` option, the
`clear` header registrations (`SessionHeader`, list scope switch, `PageHeader`) and the `top` inset, and the
`top-right` assertion in `AppToaster.test.tsx`. `toastInsets.ts` is reshaped per call 1, not kept alongside.

## Constraints

- `AppToaster` stays mounted outside `ErrorBoundary` and the router (crash reports must still surface).
- Full `npm run test` (many tests mock modules; migrating imports will break tests that spy on `sonner`), plus
  `typecheck`, `lint --max-warnings 0`, `build`, `budget`.
- e2e specs that assert on toasts: `parity-leftovers.spec.ts` (Discard refs toast — becomes a pill since
  it carries recovery info, see below), `d21-followups.spec.ts` (asserts *no* toast — still true),
  `mcp-tools.spec.ts`.

## Left to the builder

- The exact visual of the bell panel (follow existing popover/sheet primitives in `web/src/ui/`).
- Migration order (suggest by feature directory, one commit each).
- Call sites whose kind is ambiguous (plain `toast(...)` ×15): pick success/info/error by meaning.

## Calls made by the designer (owner may override)

These settle the gaps found by the builder review:

1. **Pill placement when there is no list column** (tablet stacked band, list hidden in an expanded session):
   pills sit at the band's bottom-left, **raised above the dock's top edge** when a dock/composer is present.
   `toastInsets.ts` survives in a new shape: the `clear` (header) role is deleted and replaced by a `dock`
   role (bottom bound) plus a `list` role (preferred left column). Insets become
   `--toast-inset-left/right/bottom`. Phone keeps the top strip below the TopBar.
2. **Rich descriptions.** `description` accepts `ReactNode` in memory. For persistence, callers with JSX pass a
   `historyText` string (e.g. the Discard refs + restore command, as plain copyable text); without it, a
   non-string description is dropped on reload. The history panel renders the live `ReactNode` while the tab
   lives, so the Discard recovery card keeps its copyable `<Restore command>`.
   The Discard recovery-refs notification and its failure twin (`DiscardWorktreeDialog.tsx`) use `pill: true`.
3. **Action lifetime.** An entry's action stays live for the life of the tab (no TTL), is **consumed on first
   click** (button becomes "Done", cannot double-fire), and a failing action reports through `notify.error`.
   Actions are not restored after reload.
4. **No bell mounted** (kiosk hides `app.rail`; a crashed shell unmounts it): `notify` knows whether a bell is
   registered. With no bell, error pills fall back to **no timeout** (dismiss with ×) so a failure is never lost.
   This is the only place `duration: Infinity` remains, and it lives inside `notify.ts`.
5. **"Seen".** Opening the bell panel marks every entry seen. Dismissing a pill with × marks that entry seen
   (wired through sonner `onDismiss`); an auto-closed pill does **not** (the user may not have read it). The
   bell is red while any unseen error exists.
6. **`id` semantics.** Keyed upsert: a call with an existing `id` replaces that entry, moves it to the top, and
   resets `seen`. Calls without `id` append. The global mutation error handler (`api/queryClient.ts`) passes
   an `id` derived from the mutation key so a retrying failure updates one entry instead of filling the cap.
7. History cap 50, pill timeout 8 s, max 3 visible pills.
