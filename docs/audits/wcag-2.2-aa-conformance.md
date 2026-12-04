# WCAG 2.2 AA conformance record

Status: current as of 2026-12-04. Owner: G18, #1416 (part of epic #1395).

The benchmark is **WCAG 2.2 Level AA** — already the constitution's bar (v1.2.0, "UI standards"),
so this record needs no governance amendment. It lists every Level A and AA success criterion, what
is known about it, and how it is known.

**This is not a conformance claim.** No criterion below has been verified with a screen reader, a
physical phone or a person who relies on assistive technology. §3 is the protocol for that and its
results table is empty. Until it is filled in, the honest summary is: the automated half is in
place and passing; §3 now also runs every journey and device check that can be emulated (a virtual
screen reader, emulated rotation, keyboards, safe areas and forced colours), which found and fixed
the further defects listed in §4; one known gap is open (#3668); and the part only a real screen reader
or phone can show is not done.

## 1. How to read the status column

| Status | Means | Does not mean |
|---|---|---|
| **Automated** | A named test fails if this regresses, on the routes that test covers. | That every screen is covered — the gates cover the five top-level routes on a seeded backend. |
| **Partly automated** | A tool checks the part of the criterion a tool can decide; the rest needs a person. | That the criterion is met. |
| **Inspected** | Read in the source during this audit (2026-11-27). No regression test. | That it will stay true. |
| **Gap** | A known failure, with its issue. | — |
| **Not verified** | Nobody has checked. | That it fails. |
| **N/A** | The content the criterion governs does not exist in the app. | — |

The **AT** column says whether the criterion can only be confirmed with assistive technology or a
real device (§3). Every "needed" is currently **not done**.

## 2. The matrix

Paths are relative to the repo root. "Matrix gate" is `web/e2e/cross-browser/shell-modes.spec.ts`
(axe in the real engine, every route × four layout modes); "adaptation gate" is
`web/e2e/cross-browser/wcag-adaptations.spec.ts`; "device-emulation gate" is
`web/e2e/cross-browser/wcag-device-emulation.spec.ts`; "non-text contrast gate" is
`web/e2e/cross-browser/wcag-non-text-contrast.spec.ts`. All run on Chromium, Firefox and WebKit in CI
(features an engine lacks — forced colours in WebKit, the CDP safe-area override outside Chromium — skip
there). The virtual screen reader is `@guidepup/virtual-screen-reader` under Vitest, in
`web/src/__tests__/screen-reader/`.

### Principle 1 — Perceivable

| SC | Name | Level | Status | Evidence, and what is left | AT |
|---|---|---|---|---|---|
| 1.1.1 | Non-text Content | A | Partly automated | Matrix gate: axe `image-alt`, `button-name`, `svg-img-alt`. Left: whether the alternatives are *useful* — a rendered Mermaid diagram's alternative is the fixed string "Mermaid diagram" (`web/src/features/sessions/transcript/MermaidDiagram.tsx`). | needed |
| 1.2.1 | Audio-only and Video-only (Prerecorded) | A | N/A | No audio or video playback in `web/src` (microphone capture for dictation is input). | — |
| 1.2.2 | Captions (Prerecorded) | A | N/A | As 1.2.1. | — |
| 1.2.3 | Audio Description or Media Alternative | A | N/A | As 1.2.1. | — |
| 1.2.4 | Captions (Live) | AA | N/A | As 1.2.1. | — |
| 1.2.5 | Audio Description (Prerecorded) | AA | N/A | As 1.2.1. | — |
| 1.3.1 | Info and Relationships | A | Partly automated | Matrix gate (axe structure rules); one `<main>`, named landmarks and one `<h1>` per page (`web/src/features/settings/pageContract.test.tsx`, `web/src/shell/AppShell.test.tsx`); the virtual screen reader lists the named landmarks and reaches the one `<h1>` by heading navigation (`web/src/__tests__/screen-reader/shell.sr.test.tsx`). Two accepted ARIA deviations, L2 and L4 in `docs/product/ui-a11y-analyzer-limitations.md`. Left: heading order on Sessions and the phone list screens (#3671). | needed |
| 1.3.2 | Meaningful Sequence | A | Not verified | Reading order is DOM order; nobody has listened to it. | needed |
| 1.3.3 | Sensory Characteristics | A | Automated | `web/src/__tests__/sensoryCharacteristics.test.ts` parses every user-facing string in `web/src` for instructions that rely on position, colour, shape or sound; five reading-order "above/below" phrases are allowlisted with reasons, and a seeded sentence of each kind proves it catches them. | — |
| 1.3.4 | Orientation | AA | Automated | Matrix gate runs phone-portrait and phone-landscape; no orientation lock in `web/src/pwa/manifest.ts` or in script. Device-emulation gate (D1): rotating 390×844 → 844×390 → back mid-task keeps the composer's text and focus, in an open session and in the new-session prompt. Left: a real phone's rotation. | needed |
| 1.3.5 | Identify Input Purpose | AA | Inspected | The one field that identifies the user — the optional identity on the passkey sign-in page — declares `autocomplete="username webauthn"` (`web/src/features/auth/LoginPage.tsx`). No other field collects personal information. | — |
| 1.4.1 | Use of Color | A | Partly automated | `StatusPill` pairs icon and text (`web/src/ui/Pills.test.tsx`). The current nav item is a fill plus a colour change only (`web/src/shell/regions/NavItem.tsx`); in forced colours it now gets an outline (adaptation gate). Left: the same question for every other "selected" state. | — |
| 1.4.2 | Audio Control | A | N/A | As 1.2.1. | — |
| 1.4.3 | Contrast (Minimum) | AA | Automated | `web/src/__tests__/contrast.test.ts` (every token pair, both themes); matrix gate (axe `color-contrast` on rendered pages, light theme). Left: rendered dark theme is covered by arithmetic only. | — |
| 1.4.4 | Resize Text | AA | Automated | Adaptation gate: 200% browser zoom (640×400) and text-only 200% on all five routes — nothing off-screen, clipped or squeezed out. | needed |
| 1.4.5 | Images of Text | AA | Inspected | Only the logo (exempt) and Mermaid diagrams, which are rendered images containing text; the source is shown only if rendering fails. Open question, not a decided pass. | — |
| 1.4.10 | Reflow | AA | Automated | Adaptation gate: all five routes hold at 320×568 and at 320×256 (400% of 1280×1024). Below 360px of height (`tiny:`, `index.css`, #3561) the Sessions dock is capped at 34vh and scrolls, and Pipeline scrolls as one column with a 12rem floor under the board. | needed |
| 1.4.11 | Non-text Contrast | AA | Partly automated | Token level: `web/src/__tests__/contrast.test.ts` — every focus-ring colour on every surface, every control boundary (inputs, list controls, switch, checkbox) and state fill at 3:1, all three theme blocks. Rendered: `web/e2e/cross-browser/wcag-non-text-contrast.spec.ts` measures what focus adds at every tab stop, and every form control's boundary, against the real background, light and dark. Fixed here: input borders were 1.36:1 and `--t-edge-strong` 1.6–2.2:1. Unchecked native checkboxes and radios, and the browser's default focus ring where the app sets none, keep the user agent's appearance (exempt under 1.4.11; WebKit's is 1.6–2.8:1) — measured and published, not gated. Left: icons and other graphics. | — |
| 1.4.12 | Text Spacing | AA | Automated | Adaptation gate: the criterion's four overrides on a 390px phone, all five routes. | — |
| 1.4.13 | Content on Hover or Focus | AA | Inspected | One custom tooltip (`web/src/shell/regions/NavItem.tsx`): Escape dismisses it, it persists until blur or mouse-leave; "hoverable" is inferred from the markup, not tested. Native `title` tooltips are user-agent controlled. | — |

### Principle 2 — Operable

| SC | Name | Level | Status | Evidence, and what is left | AT |
|---|---|---|---|---|---|
| 2.1.1 | Keyboard | A | Partly automated | `web/e2e/keyboard-nav.spec.ts`; adaptation gate tabs through every route; device-emulation gate (D8) runs J1 and J7 with the keyboard alone on a phone-sized touch viewport. Left: every action on every screen; two menus without arrow keys (#3670); a real hardware keyboard on iOS and Android. | needed |
| 2.1.2 | No Keyboard Trap | A | Automated | Device-emulation gate: forward and backward tab walks on every route, desktop and phone, must leave every loop (a seeded trap is caught); the Help dialog keeps focus in and releases it on Escape. Virtual screen reader: Tab and Shift+Tab stay in `ConfirmDialog`, Escape returns to the trigger (`web/src/__tests__/screen-reader/dialogMenu.sr.test.tsx`). | needed |
| 2.1.4 | Character Key Shortcuts | A | Automated | The Roadmap inbox's single-key shortcuts run from the list's own key handler, so they are active only while it has focus (`web/src/features/roadmap/inbox/InboxScopeBody.test.tsx`; was page-wide, fixed by #3562). Session-list keys were already focus-scoped. Left: a pass with speech input. | needed |
| 2.2.1 | Timing Adjustable | A | Automated | Archive and triage Undo toasts no longer dismiss themselves (`web/src/api/__tests__/triageHooks.test.tsx`; were 6–8 s, fixed by #3563). Plain notification toasts still time out, and carry no action. | needed |
| 2.2.2 | Pause, Stop, Hide | A | Partly automated | Adaptation gate: nothing animates under `prefers-reduced-motion`, with a control showing the same page does animate otherwise. Left: there is no pause for someone who has not set that preference, and the kiosk attract cycle (`web/src/shell/useAttractCycle.ts`) has none at all. | — |
| 2.3.1 | Three Flashes or Below Threshold | A | Inspected | Motion is a pulse, a spinner and a shimmer; nothing flashes. | — |
| 2.4.1 | Bypass Blocks | A | Automated | Matrix gate (axe `bypass`, `region`): landmarks and headings are the mechanism. There is no skip link. | needed |
| 2.4.2 | Page Titled | A | Automated | `web/src/features/settings/pageContract.test.tsx` asserts `document.title` per page. | — |
| 2.4.3 | Focus Order | A | Partly automated | Device-emulation gate: no `tabindex` above 0 on any route, Tab follows DOM order, and the order of landmarks visited is pinned per route and viewport. Left: whether that order makes sense to a person — e.g. Tab from an empty Sessions prompt never reaches the section bar (#3671). | needed |
| 2.4.4 | Link Purpose (In Context) | A | Partly automated | Matrix gate (axe `link-name`). Left: whether the names are meaningful out of context. | needed |
| 2.4.5 | Multiple Ways | AA | Inspected | Section nav plus the command palette (`web/src/features/palette/AppPalette.tsx`, Ctrl+K). The palette has no visible button, so a pointer-only user has one way. | — |
| 2.4.6 | Headings and Labels | AA | Partly automated | One `<h1>` per page (page contract); axe `label`, `empty-heading`. Left: whether they describe the content. | needed |
| 2.4.7 | Focus Visible | AA | Automated | Adaptation gate: every tab stop on every route paints differently when focused — and, in forced colours, has a real outline. Fixed here: it was 0 of 81 stops in forced colours (`web/src/index.css`). | needed |
| 2.4.11 | Focus Not Obscured (Minimum) | AA | Automated | Adaptation gate at 1280×800: no focused control is wholly covered. Device-emulation gate (D2): with the viewport cut to 390×420, as a resizing software keyboard does, the composer, every tab stop and every Settings field stay on screen and uncovered. Left: iOS, whose keyboard overlays the page instead of resizing it. | needed |
| 2.5.1 | Pointer Gestures | A | Inspected | Card swipe repeats in the row menu; the browser tab's pinch has zoom buttons (`web/src/lib/useSwipeAction.ts`). | needed |
| 2.5.2 | Pointer Cancellation | A | Inspected | No action fires on pointer-down; down handlers only start a drag or close a menu. | — |
| 2.5.3 | Label in Name | A | Gap | #3668. The permission card's "Allow once" is named "Allow <tool>: <path>" (found by `web/src/__tests__/screen-reader/pendingPanels.sr.test.tsx`). Elsewhere: matrix gate (axe `label-content-name-mismatch`); one failure was fixed under #1412. | needed |
| 2.5.4 | Motion Actuation | A | N/A | No device-motion or orientation input. | — |
| 2.5.7 | Dragging Movements | AA | Automated | The sidebar resizer toggles narrow/wide on double-click, with Narrow/Wide buttons in Settings › Appearance, beside its arrow keys (`web/src/features/sessions/list/SidebarResizer.test.tsx`; fixed by #3564). Other drags already had an alternative. | needed |
| 2.5.8 | Target Size (Minimum) | AA | Automated | Matrix gate (24px, and the app's own 44px on touch) and `web/e2e/touch-targets.spec.ts`. Left: real fingers. | needed |

### Principle 3 — Understandable

| SC | Name | Level | Status | Evidence, and what is left | AT |
|---|---|---|---|---|---|
| 3.1.1 | Language of Page | A | Automated | Matrix gate (axe `html-has-lang`); `web/index.html` declares `lang="en"`. | — |
| 3.1.2 | Language of Parts | AA | Not verified | The interface is English. Transcript content in another language is not marked. | needed |
| 3.2.1 | On Focus | A | Automated | Device-emulation gate: across the whole tab walk on every route, focusing a control never changes the URL, opens a dialog or moves focus (a seeded focus-moving handler is caught). | — |
| 3.2.2 | On Input | A | Automated | Device-emulation gate: changing every checkbox, switch and select on Settings General, Appearance, Sessions and Plugins leaves the URL and focus alone. A saving switch is `busy` (`aria-disabled`, toggles ignored), never `disabled`, which dropped focus to the page top (`web/src/ui/Switch.test.tsx`; was #3669, all five call sites fixed here). | — |
| 3.2.3 | Consistent Navigation | AA | Inspected | Navigation is the shell's, not each page's (`web/src/shell/visibilityMatrix.test.tsx` pins which region exists in which mode). | — |
| 3.2.4 | Consistent Identification | AA | Not verified | — | — |
| 3.2.6 | Consistent Help | A | Inspected | Help is rendered by the shell in the same place on every page (`web/src/shell/regions/GlobalActions.tsx`). | — |
| 3.3.1 | Error Identification | A | Automated | `web/src/ui/Field.tsx` renders the error as `role="alert"` wired by `aria-describedby` (`web/src/ui/FormControls.test.tsx`); the virtual screen reader hears a focused invalid field as "textbox, <label>, <value>, <hint>. <error>, invalid" and a changed error once (`web/src/__tests__/screen-reader/field.sr.test.tsx`). `aria-invalid` is still the caller's job. Left: whether a real reader speaks an inserted alert. | needed |
| 3.3.2 | Labels or Instructions | A | Partly automated | Matrix gate (axe `label`, `select-name`). | needed |
| 3.3.3 | Error Suggestion | AA | Not verified | — | — |
| 3.3.4 | Error Prevention (Legal, Financial, Data) | AA | Inspected | Destructive actions confirm, with a typed tier for the worst (`web/src/ui/ConfirmDialog.tsx`); archive is undoable — but see 2.2.1. | — |
| 3.3.7 | Redundant Entry | A | Inspected | No flow found that asks again for something already entered. | — |
| 3.3.8 | Accessible Authentication (Minimum) | AA | Inspected | Identity is the tailnet's, or a passkey on an exposed install (`web/src/features/auth/LoginPage.tsx`): no password, CAPTCHA or code to remember or transcribe. Adding an account shows a device code as selectable text with no copy button (`web/src/features/accounts/DeviceCodePanel.tsx`); the entry happens on the provider's site. Left: the passkey prompt with a screen reader. | needed |

### Principle 4 — Robust

| SC | Name | Level | Status | Evidence, and what is left | AT |
|---|---|---|---|---|---|
| 4.1.2 | Name, Role, Value | A | Partly automated | Matrix gate, the `jest-axe` suites (`web/src/features/sessions/list/a11y.test.tsx`) and the virtual screen reader (`web/src/__tests__/screen-reader/`): permission and question answers are named, dialog and menu roles and names are spoken. Fixed here: the session ⋯ menu took no focus and had no arrow keys. Left: #3670, #3671, deviations L2–L4, and what a real screen reader says. | needed |
| 4.1.3 | Status Messages | AA | Automated | Virtual screen reader (`web/src/__tests__/screen-reader/`): new assistant output is spoken once per finished block, never per token or on re-render; a hand-back once; the Undo toast once, politely; a daemon outage and its recovery once each; a connection drop as "Reconnecting…" (role=status, also in the device-emulation gate). Fixed here: output was spoken per token and repeated, and neither half of a daemon outage was spoken. Left: real readers' queueing and verbosity. | needed |

(4.1.1 Parsing was removed in WCAG 2.2.)

### Totals

55 criteria: 20 automated, 11 partly automated, 12 inspected, 1 with a known gap, 4 not verified, 7 not applicable.
26 need assistive technology or a device to confirm; 0 of those are done by a person — §3 lists what is emulated for each.

## 3. Assistive technology and device verification — emulated; not yet run by a person

This needs a person with the hardware. It cannot be done by an agent, by emulation, or by reading
the accessibility tree: the point is what the combination of a real screen reader and a real
browser does with the page.

### What is automated today, and what is still a person's job

Every journey and device check below has an automated stand-in. Each stand-in includes a seeded
defect proving it can fail. None of them replaces the person: a virtual screen reader speaks the
accessibility tree by the spec, not what NVDA, VoiceOver or TalkBack do with a real browser's tree,
and an emulated viewport is not a phone.

| # | Automated stand-in | Still needs a person, because |
|---|---|---|
| J1 | `shell.sr.test.tsx`: named landmarks, one `h1` by heading navigation, the current section spoken as "current page" (Sessions, Settings). Device-emulation gate: all five sections by keyboard on a phone, each with its title and a heading. | Real readers' landmark and title announcements; Pipeline, Roadmap and Delivery are not rendered in jsdom. |
| J2 | Device-emulation gate D1: the new-session prompt keeps its text and focus through rotation. | Creating a session against a real backend and hearing it announced: not seeded. |
| J3 | `sessionOutput.sr.test.tsx`: a streamed reply spoken once, when its block closes; tool activity and re-renders silent. `pendingPanels.sr.test.tsx`: a permission request takes focus and every answer is named. | Real readers' interruption and queueing. |
| J4 | `sessionOutput.sr.test.tsx`: a hand-back spoken once as "<label> — <reason>". `pendingPanels.sr.test.tsx`: the question, then its options with positions, in order. | As J3; option state on focus is #3671. |
| J5 | `undoToast.sr.test.tsx`: the Undo toast is announced once, politely, Undo is reachable by Tab, and it is still there a minute later. | Whether a real reader speaks a toast inserted into its region. |
| J6 | `field.sr.test.tsx`: an invalid field is read with its error and "invalid"; a changed error is announced once. | Save's result announcement; a real reader on an inserted `role="alert"`. |
| J7 | `dialogMenu.sr.test.tsx` and the device-emulation gate: focus moves in, Tab is held inside the dialog, Escape closes and returns focus, for a dialog, the session ⋯ menu, the effort menu and the phone More sheet. | Real readers' modal handling (virtual cursor escaping a modal). |
| J8 | `connection.sr.test.tsx`: daemon outage and recovery each spoken once. Device-emulation gate: a dropped socket shows "Reconnecting…" in a status region, then "Connection lost"; the composer keeps its draft; both clear on reconnect. | Airplane mode on a real radio; the session strip's recovery wording (#3671). |
| D1 | Device-emulation gate: rotate 390×844 ↔ 844×390 mid-task, composer keeps text and focus. | A real phone's rotation and its keyboard dismissal. |
| D2 | Device-emulation gate: viewport cut to 390×420 with the composer and Settings fields focused — each stays on screen, uncovered, and the page title stays visible. | iOS overlays its keyboard instead of resizing the page; only Android's behaviour is modelled. |
| D3 | Device-emulation gate (Chromium, CDP safe-area override): no control under the notch or home indicator, portrait and landscape, five routes plus an open session; `viewport-fit=cover` checked on every engine. | Rounded corners; a real notch. |
| D4 | Adaptation gate: 200% zoom and text-only 200%; text-spacing overrides on a phone. | OS-level Larger Text, which scales differently from CSS. |
| D5 | Adaptation gate: 320×256 and 320×568 reflow. | A real browser at 400%. |
| D6 | Adaptation gate: nothing animates under `prefers-reduced-motion`, with a control that does animate otherwise. | The OS setting reaching the browser. |
| D7 | Adaptation gate (light) and device-emulation gate (light and dark): every stop has an outline, no control disappears, the current section and selected tab stay distinguishable. | Real Windows contrast themes, whose palettes differ from the emulation. |
| D8 | Device-emulation gate: J1 and J7 keyboard-only on a phone-sized touch viewport; no trap, no change of context on focus or input. | A Bluetooth keyboard on iOS and Android. |
| D9 | Accessible names asserted throughout (axe, the virtual screen reader). | Switch Control scanning and Voice Control targeting — no emulation exists. |

### Combinations

| Id | Assistive technology | Browser | Platform | Note |
|---|---|---|---|---|
| VO-iOS | VoiceOver | Safari | iPhone | The primary phone path. |
| NVDA | NVDA | Firefox or Chrome | Windows | A Windows VM is available on a session runner — `docs/runbooks/windows-vm-on-a-session-runner.md`. |
| TB | TalkBack | Chrome | Android phone | |
| HC | Contrast theme (forced colours) | Edge or Chrome | Windows | Same VM. No screen reader needed. |

### Journeys

Run each journey in each combination. Use a build with seeded or throwaway data — never record a
real prompt, account name or transcript in the results.

| # | Journey | What to listen and look for |
|---|---|---|
| J1 | Open the app; move between Sessions, Pipeline, Roadmap, Delivery, Settings. | Each page announces its title and one heading. Landmarks are listed and named. The current section is identifiable. |
| J2 | Start a session: choose a repo, type a prompt, Create. | Every control has a name. The new session is announced. Focus lands somewhere sensible. |
| J3 | Open a working session; wait for output; answer a permission request. | New output is announced once, not per token and not twice. The permission request interrupts. The answer buttons are reachable and named. |
| J4 | A session hands back with a question; answer it. | The hand-back is announced. The question and its options read in order. |
| J5 | Archive a session, then undo. | The toast is announced, stays until dismissed, and Undo can be reached. |
| J6 | Settings: change a value, trigger a validation error, fix it, save. | The error is announced and tied to its field. Save's result is announced. |
| J7 | Open and close a dialog and a menu. | Focus moves in, is trapped in the dialog, and returns to the trigger. Escape closes. |
| J8 | Lose the connection (airplane mode), then restore it. | The outage and the recovery are both announced. Nothing is lost from the composer. |

### Device checks (no screen reader)

| # | Check | How | Pass when |
|---|---|---|---|
| D1 | Rotation | Rotate mid-task on J2 and J3, both phones. | Nothing is lost; the composer keeps its text and focus. |
| D2 | Software keyboard | Focus the composer and each Settings field. | The focused field and the page header stay visible above the keyboard. |
| D3 | Safe areas | Notched iPhone, portrait and both landscapes. | Nothing sits under the notch, the home indicator or the rounded corners. |
| D4 | Large text | iOS Larger Text and Android font size at maximum; desktop browser at 200%. | No clipped or overlapping text; every control still reachable. |
| D5 | 400% zoom | Desktop browser, 1280×1024 window, 400%. | One-direction scrolling only. |
| D6 | Reduced motion | The OS setting, on each platform. | No pulse, shimmer or slide. |
| D7 | Forced colours | Windows contrast themes, light and dark. | Focus is always visible; the current section and selected tab are distinguishable; no control disappears. |
| D8 | Hardware keyboard | Bluetooth keyboard on iPhone and Android. | J1–J7 complete without touching the screen. |
| D9 | Switch or voice control | iOS Switch Control or Voice Control, one pass of J2. | Every control can be targeted by name or by scanning. |

### Results

Record one row per combination × journey or check. A failure gets an issue and its row in §2 changes.

| Date | Tester | Combination (with versions) | Journey / check | Result | Issue |
|---|---|---|---|---|---|
| — | — | — | — | not run | — |

## 4. What this audit changed

### 2026-12-04 — the emulated half of §3 (#1416)

The stand-ins above found and fixed:

- **Session output spoken per token and repeated** (4.1.3, J3). `SessionAriaLive` rewrote its region
  on every delta and re-render ("The", "The fix", "The fix is in"…). It now speaks each text block once,
  when it closes.
- **A daemon outage and its recovery were both silent** (4.1.3, J8). The banner was the live region,
  inserted already holding its text and removed on recovery. A persistent status region now says both.
- **Decorative emoji read in button names** ("writing hand Write a response") on the question card.
- **Input boundaries at 1.36:1** (1.4.11). Text fields and list controls used the decorative `--t-edge`;
  `--t-edge-strong`, the control outline, was itself 1.6–2.2:1. It now clears 3:1 in all three theme
  blocks and every input uses it.
- **Every saving switch dropped focus to the page top** (3.2.2): `Switch` set `disabled` on the control
  just toggled. It now takes `busy` (`aria-disabled`, `aria-busy`, toggles ignored), and all five
  saving switches use it — #3669, fixed here.
- **The sidebar resizer vanished in forced colours**, and **every session tab looked selected** there.
- **The nav rail cut off Settings at 390px of height** and sat in the home-indicator band; the Mode and
  Model pickers sat in that band in landscape.
- **The session ⋯ menu took no focus and had no arrow keys** (2.1.1, 4.1.2); two siblings are #3670.
- **Native selects showed no focus at all in WebKit** (2.4.7) — WebKit never paints a `ring-*`
  box-shadow on a native control; `select:focus-visible` joined the checkbox/radio outline rule.
- **The phone More sheet stayed open over the new page**, holding focus, after following a link.

Filed, not fixed: #3668 (2.5.3), #3670 (menus), #3671 (heading order, option state,
reconnect wording, Sessions tab order).

### 2026-11-27

- **Forced-colours focus** (2.4.7). Every focus ring is a box-shadow beside `outline-none`; forced
  colours removes shadows, so nothing marked focus — measured 0 of 81 tab stops. One unlayered
  rule in `web/src/index.css` restores an outline for every control, present and future, and marks
  the current page and selected tab.
- **The seeded backend rendered two error pages.** `/pipeline` and `/roadmap` threw on the seed's
  default response, so the #1412 matrix had been scanning "This page hit a problem" for those
  routes, and every route wore a false "Can't reach the session daemon" banner. Fixed in
  `web/e2e/fixtures/seed.ts`; settling now refuses an error page (`web/e2e/support/routes.ts`).
- **Pipeline health lanes** (1.4.3, 2.5.3), hidden until the seed rendered the page: unwired lanes
  were dimmed with opacity to 2.4–4.3:1, and each lane's `aria-label` replaced its visible title
  (`web/src/pipeline/HealthHeader.tsx`). **Daemon-health pill** (4.1.2): its subject was an
  `aria-label` a role-less span may not carry (`web/src/shell/DaemonHealthIndicator.tsx`).
- **The adaptation gate** — reflow, zoom, text size, text spacing, reduced motion, focus, forced
  colours — with seeded defects proving each check can fail.

Four gaps were found and filed — #3561 (1.4.10), #3562 (2.1.4), #3563 (2.2.1), #3564 (2.5.7).
All four were fixed while this was in review; their rows above name the test that now holds each.
