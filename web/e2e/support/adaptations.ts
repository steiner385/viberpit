/**
 * Assertions for the user-adaptation half of WCAG 2.2 AA (#1416, G18): what happens
 * to the page when the READER changes the conditions — zoom, text size, text
 * spacing, reduced motion, forced colours, keyboard-only focus.
 *
 * axe cannot see any of this: it scans one static render at one size. These
 * measure the engine's layout and computed style after the condition is applied,
 * the same way `geometry.ts` does for the viewport matrix, and the seeded-defect
 * tests in `wcag-adaptations.spec.ts` prove each one can fail.
 *
 * What these CANNOT stand in for is said once, in
 * `docs/audits/wcag-2.2-aa-conformance.md`: an emulated media feature is not a
 * screen reader, a software keyboard or a person.
 */
import { expect, type Locator, type Page } from '@playwright/test'

/** SC 1.4.10 Reflow: 1280×1024 CSS px at 400% zoom. */
export const REFLOW_VIEWPORT = { width: 320, height: 256 } as const
/** SC 1.4.4 Resize Text by browser zoom: 1280×800 at 200%. */
export const ZOOM_200_VIEWPORT = { width: 640, height: 400 } as const
/** One touch-target row (`--target`): the least a scroll pane must show to be usable. */
export const MIN_SCROLL_PANE_PX = 44

/** SC 1.4.12 Text Spacing — the four overrides, verbatim from the criterion. */
export const TEXT_SPACING_CSS = `
  * { line-height: 1.5 !important; letter-spacing: 0.12em !important; word-spacing: 0.16em !important; }
  p { margin-bottom: 2em !important; }
`
/** Text-only 200% (Firefox "Zoom text only", an OS font-size setting): every size is rem. */
export const TEXT_200_CSS = 'html { font-size: 200% !important; }'
/** Computed style is read mid-transition otherwise; the assertion wants the end state. */
export const NO_TRANSITIONS_CSS = '*, *::before, *::after { transition: none !important; }'

/**
 * Text or controls laid out beyond the left/right edge of the viewport that no
 * horizontally scrolling ancestor can bring back — content the reader cannot reach
 * by scrolling in one direction. (`expectNoHorizontalOverflow` cannot see this in
 * this app: `html, body { overflow: hidden }` means the document never scrolls.)
 */
export async function contentOutsideViewport(page: Page): Promise<string[]> {
  return page.evaluate(() => {
    const viewportWidth = document.documentElement.clientWidth
    const scrollsSideways = (from: Element | null): boolean => {
      for (let el = from; el; el = el.parentElement) {
        const overflowX = getComputedStyle(el).overflowX
        if ((overflowX === 'auto' || overflowX === 'scroll') && el.scrollWidth > el.clientWidth) return true
      }
      return false
    }
    const offenders: string[] = []
    for (const el of document.querySelectorAll('body *')) {
      if (!(el instanceof HTMLElement)) continue
      const style = getComputedStyle(el)
      if (style.visibility === 'hidden' || style.display === 'none') continue
      const box = el.getBoundingClientRect()
      if (box.width <= 1 || box.height <= 1) continue // nothing, or visually-hidden text
      if (box.right <= viewportWidth + 1 && box.left >= -1) continue
      const carriesContent = el.matches('a, button, input, select, textarea, [role]')
        || [...el.childNodes].some((n) => n.nodeType === 3 && n.textContent?.trim())
      if (!carriesContent || scrollsSideways(el.parentElement)) continue
      const name = (el.getAttribute('aria-label') ?? el.textContent ?? '').trim().slice(0, 40)
      offenders.push(`${el.tagName.toLowerCase()} "${name}" spans ${Math.round(box.left)}..${Math.round(box.right)} of ${viewportWidth}`)
    }
    return offenders
  })
}

export async function expectContentWithinViewport(page: Page): Promise<void> {
  const offenders = await contentOutsideViewport(page)
  expect(offenders, 'content beyond the viewport edge with no way to scroll to it').toEqual([])
}

/**
 * Vertically scrolling panes too short to show one row. The shell is a fixed-height
 * column, so when fixed chrome outgrows a small viewport the document does not
 * scroll — the pane that holds the content is squeezed instead, to nothing.
 */
export async function starvedScrollPanes(page: Page, minPx = MIN_SCROLL_PANE_PX): Promise<string[]> {
  return page.evaluate((min) => {
    const offenders: string[] = []
    for (const el of document.querySelectorAll('body *')) {
      const overflowY = getComputedStyle(el).overflowY
      if (overflowY !== 'auto' && overflowY !== 'scroll') continue
      if (el.scrollHeight <= el.clientHeight + 1 || el.clientHeight >= min) continue
      const region = el.closest('[data-region]')?.getAttribute('data-region') ?? 'no region'
      offenders.push(`${region}: ${el.clientHeight}px visible of ${el.scrollHeight}px`)
    }
    return offenders
  }, minPx)
}

export async function expectScrollPanesUsable(page: Page): Promise<void> {
  const offenders = await starvedScrollPanes(page)
  expect(offenders, `scroll pane shorter than ${MIN_SCROLL_PANE_PX}px — its content is unreachable`).toEqual([])
}

/** Names of animations still running (SC 2.3.3 / 2.2.2 under `prefers-reduced-motion`). */
export async function runningAnimations(page: Page): Promise<string[]> {
  return page.evaluate(() => document.getAnimations()
    .filter((a) => a.playState === 'running')
    .map((a) => (a as CSSAnimation).animationName ?? 'transition'))
}

export interface FocusStop {
  /** Tag plus accessible-ish name, for the failure message. */
  what: string
  /** Something painted differently because of focus (SC 2.4.7). */
  hasIndicator: boolean
  /** A real outline — the only indicator forced colours keeps. */
  hasOutline: boolean
  /** No point of the control is on top at its own position (SC 2.4.11). */
  obscured: boolean
}

/**
 * Put the sequential-focus starting point at the very start (or end) of the
 * document, so the next Tab (Shift+Tab) lands on the first (last) stop. A page
 * that autofocuses a control would otherwise start the walk wherever it chose —
 * on Sessions, the dock prompt, whose Tab enters the list (#1416).
 */
export async function focusDocumentEdge(page: Page, edge: 'start' | 'end' = 'start'): Promise<void> {
  await page.evaluate((at) => {
    document.querySelector('[data-walk-origin]')?.remove()
    const origin = document.createElement('span')
    origin.tabIndex = -1
    origin.dataset.walkOrigin = ''
    if (at === 'start') document.body.prepend(origin)
    else document.body.append(origin)
    origin.focus({ preventScroll: true })
  }, edge)
}

/**
 * Tab through the page from the top and describe every stop. Ends when focus
 * returns to a control already seen (the trap or the wrap) or after `max` stops.
 */
export async function walkFocus(page: Page, max = 80): Promise<FocusStop[]> {
  await page.addStyleTag({ content: NO_TRANSITIONS_CSS })
  await focusDocumentEdge(page)
  const stops: FocusStop[] = []
  const seen = new Set<string>()
  for (let i = 0; i < max; i++) {
    await page.keyboard.press('Tab')
    // Where it comes to rest BEFORE the paint probe below blurs and re-focuses it:
    // that round trip cancels WebKit's still-running scroll-into-view.
    const placement = await focusedPlacement(page)
    const stop = await page.evaluate(() => {
      const el = document.activeElement
      if (!(el instanceof HTMLElement) || el === document.body) return null
      const paint = () => {
        const s = getComputedStyle(el)
        const outline = s.outlineStyle !== 'none' && parseFloat(s.outlineWidth) > 0
        // A stretched-link control draws its ring on `::after` (`ui/StatTiles`).
        const pseudo = ['::before', '::after'].map((p) => getComputedStyle(el, p).boxShadow)
        return { outline, key: [outline && `${s.outlineWidth} ${s.outlineColor}`, s.boxShadow, s.backgroundColor, s.borderColor, ...pseudo].join('|') }
      }
      const focused = paint()
      // Same element, minus focus. `focus()` after a key press keeps `:focus-visible`.
      el.blur()
      const blurred = paint()
      el.focus({ preventScroll: true })
      const box = el.getBoundingClientRect()
      const name = (el.getAttribute('aria-label') ?? el.textContent ?? '').trim().slice(0, 40)
      return {
        id: `${el.tagName}|${name}|${Math.round(box.left)},${Math.round(box.top)}`,
        what: `${el.tagName.toLowerCase()} "${name}"`,
        hasIndicator: focused.key !== blurred.key,
        hasOutline: focused.outline,
      }
    })
    if (!stop) continue
    if (seen.has(stop.id)) break
    seen.add(stop.id)
    stops.push({ what: stop.what, hasIndicator: stop.hasIndicator, hasOutline: stop.hasOutline, obscured: placement?.obscured ?? true })
  }
  return stops
}

export interface FocusedPlacement {
  what: string
  /** The whole box is inside the viewport. */
  inViewport: boolean
  /** No sampled point of the control is on top at its own position (SC 2.4.11) — covered, or off-screen. */
  obscured: boolean
}

/** Where the focused control sits: on screen, and not wholly covered. `null` with nothing focused. */
export async function focusedPlacement(page: Page): Promise<FocusedPlacement | null> {
  return page.evaluate(async () => {
    // Measure where the control comes to rest. WebKit reveals a newly focused
    // control (and applies a viewport resize) over several frames — a Settings
    // field first lands under the sticky Save bar, then scrolls clear of it by the
    // form's `scroll-padding-bottom` — so one read can catch it mid-move.
    const frame = () => new Promise((r) => requestAnimationFrame(r))
    let last = ''
    for (let i = 0; i < 30; i++) {
      await frame()
      const r = document.activeElement?.getBoundingClientRect()
      const now = r ? `${r.left},${r.top},${r.width},${r.height}` : ''
      if (now === last) break
      last = now
    }
    const el = document.activeElement
    if (!(el instanceof HTMLElement) || el === document.body) return null
    const box = el.getBoundingClientRect()
    const inset = (lo: number, size: number, f: number) => lo + Math.min(Math.max(size * f, 1), size - 1)
    const onTop = [[0.5, 0.5], [0.1, 0.1], [0.9, 0.1], [0.1, 0.9], [0.9, 0.9]].some(([fx, fy]) => {
      const hit = document.elementFromPoint(inset(box.left, box.width, fx), inset(box.top, box.height, fy))
      return !!hit && (el.contains(hit) || hit.contains(el))
    })
    const vw = document.documentElement.clientWidth
    const vh = document.documentElement.clientHeight
    return {
      what: `${el.tagName.toLowerCase()} "${(el.getAttribute('aria-label') ?? el.textContent ?? '').trim().slice(0, 40)}"`,
      inViewport: box.left >= -1 && box.top >= -1 && box.right <= vw + 1 && box.bottom <= vh + 1,
      obscured: !onTop,
    }
  })
}

/**
 * Press `key` `presses` times and report every stop that left `container` —
 * a modal dialog must keep Tab and Shift+Tab inside itself (J7).
 */
export async function focusEscapes(page: Page, container: Locator, key: 'Tab' | 'Shift+Tab', presses = 8): Promise<string[]> {
  const escapes: string[] = []
  for (let i = 0; i < presses; i++) {
    await page.keyboard.press(key)
    const inside = await container.evaluate((c) => c.contains(document.activeElement))
    if (!inside) {
      escapes.push(await page.evaluate(() => {
        const el = document.activeElement
        return el ? `${el.tagName.toLowerCase()} "${(el.getAttribute('aria-label') ?? el.textContent ?? '').trim().slice(0, 40)}"` : 'nothing'
      }))
    }
  }
  return escapes
}

// ── Keyboard operation: SC 2.1.2, 2.4.3, 3.2.1, 3.2.2 ─────────────────────────

/** One press of Tab (or Shift+Tab) in `walkTabOrder`. */
export interface TabStep {
  /** Stable per-element id for this page load; `null` when focus left the page's controls (body). */
  id: number | null
  /** Tag plus accessible-ish name, for messages and evidence. */
  what: string
  /** The landmark around the stop, e.g. `navigation "Sections"`; `none` outside every landmark. */
  landmark: string
  /** `pathname + search + hash` once the press settled. */
  url: string
  /** Dialogs open once the press settled. */
  dialogs: number
  /** Elements that received focus during the press. More than one: script moved focus on top of the key's own move. */
  focusins: number
  /** Focus was somewhere else a frame later — a deferred `focus()` from a focus handler. */
  movedAfter: boolean
  /** The stop comes after the previous one in DOM order (before it, walking backwards). */
  domOrder: boolean
}

export interface TabWalk {
  steps: TabStep[]
  /** `wrapped`: focus went round the whole page. `loop`: it circled a subset. `limit`: neither within `max`. */
  end: 'wrapped' | 'loop' | 'limit'
  /** The circled subset when `end === 'loop'`. */
  loop: TabStep[]
}

/** Read the focused element after a key press has settled (two frames and a tick). */
async function settledStep(page: Page, reverse: boolean): Promise<TabStep> {
  return page.evaluate(async (backwards) => {
    type Walk = { ids: WeakMap<Element, number>; next: number; log: Element[]; prev: Element | null }
    const w = window as unknown as { __vpWalk?: Walk }
    if (!w.__vpWalk) {
      const walk: Walk = { ids: new WeakMap(), next: 1, log: [], prev: null }
      // Capture-phase `focus`, not `focusin`: a handler that moves focus from inside
      // its own `focus` event suppresses the first element's `focusin`.
      document.addEventListener('focus', (e) => { if (e.target instanceof Element) walk.log.push(e.target) }, true)
      w.__vpWalk = walk
    }
    const walk = w.__vpWalk
    const idOf = (el: Element) => {
      if (!walk.ids.has(el)) walk.ids.set(el, walk.next++)
      return walk.ids.get(el) as number
    }
    const current = () => {
      const el = document.activeElement
      return !el || el === document.body || el === document.documentElement || el.hasAttribute('data-walk-origin') ? null : el
    }
    const atPress = current()
    await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)))
    await new Promise((r) => setTimeout(r, 30))
    const el = current()
    const focusins = new Set(walk.log.filter((t) => !t.hasAttribute('data-walk-origin'))).size
    walk.log = []
    const landmarkOf = (from: Element): string => {
      const sectioned = (n: Element) => !!n.parentElement?.closest('main, article, aside, nav, section, [role=main], [role=region], [role=complementary], [role=navigation]')
      for (let n: Element | null = from; n && n !== document.body; n = n.parentElement) {
        const tag = n.tagName.toLowerCase()
        const labelledBy = n.getAttribute('aria-labelledby')
        const label = n.getAttribute('aria-label')
          ?? (labelledBy ? document.getElementById(labelledBy)?.textContent?.trim() ?? null : null)
        let role = n.getAttribute('role')
        if (!role) {
          if (tag === 'nav') role = 'navigation'
          else if (tag === 'main') role = 'main'
          else if (tag === 'aside') role = 'complementary'
          else if (tag === 'dialog') role = 'dialog'
          else if (tag === 'header' && !sectioned(n)) role = 'banner'
          else if (tag === 'footer' && !sectioned(n)) role = 'contentinfo'
          else if (tag === 'section' && label) role = 'region'
          else if (tag === 'form' && label) role = 'form'
        }
        if (role && ['banner', 'navigation', 'main', 'complementary', 'contentinfo', 'region', 'form', 'search', 'dialog', 'alertdialog'].includes(role)) {
          return label ? `${role} "${label}"` : role
        }
      }
      return 'none'
    }
    const dialogs = [...document.querySelectorAll('[role=dialog], [role=alertdialog], dialog[open]')]
      .filter((d) => d.getBoundingClientRect().width > 0).length
    const url = location.pathname + location.search + location.hash
    if (!el) {
      walk.prev = null // focus left the page: the next stop starts a new pass, not a step back
      return { id: null, what: 'document', landmark: 'none', url, dialogs, focusins, movedAfter: atPress !== el, domOrder: true }
    }
    const prev = walk.prev
    walk.prev = el
    const following = prev ? !!(prev.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING) : true
    const name = (el.getAttribute('aria-label') ?? el.textContent ?? '').trim().slice(0, 40)
    return {
      id: idOf(el),
      what: `${el.tagName.toLowerCase()} "${name}"`,
      landmark: landmarkOf(el),
      url,
      dialogs,
      focusins,
      movedAfter: atPress !== el,
      domOrder: prev === null || (backwards ? !following : following),
    }
  }, reverse)
}

/**
 * The first or last stop of the page's sequential focus order (positive
 * tabindex first, then DOM order): its walk id (when a walk is installed) and
 * whether it has focus now. With `focus`, focus it — entering the page from the
 * browser's chrome lands exactly there.
 */
async function tabEdge(page: Page, edge: 'first' | 'last', focus = false): Promise<{ id: number | null; focused: boolean }> {
  return page.evaluate(({ which, take }) => {
    const order = [...document.querySelectorAll<HTMLElement>(
      'a[href], button, input:not([type=hidden]), select, textarea, summary, [tabindex], [contenteditable="true"]',
    )].filter((el) => el.tabIndex >= 0 && !(el as HTMLButtonElement).disabled
      && !el.closest('[inert], [hidden], [aria-hidden="true"]')
      && el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible')
      .map((el, i) => ({ el, i, rank: el.tabIndex > 0 ? el.tabIndex : Number.POSITIVE_INFINITY }))
      .sort((a, b) => a.rank - b.rank || a.i - b.i)
    const el = (which === 'first' ? order[0] : order[order.length - 1])?.el
    if (!el) return { id: null, focused: false }
    const focused = document.activeElement === el
    if (take) el.focus()
    const walk = (window as unknown as { __vpWalk?: { ids: WeakMap<Element, number>; next: number } }).__vpWalk
    if (walk && !walk.ids.has(el)) walk.ids.set(el, walk.next++)
    return { id: walk?.ids.get(el) ?? null, focused }
  }, { which: edge, take: focus })
}

/**
 * Press Tab / Shift+Tab the way a browser window does, edges included. At the
 * last (first) stop, Chromium and WebKit move focus out to the document, and
 * the next press comes back in at the other end. Playwright's Firefox has no
 * browser chrome to leave to: focus just stays put on the edge stop, so a
 * keyboard walk there would read the page's last control as a one-stop trap.
 * When focus did not move AND it sits on the edge in the key's direction, the
 * round trip is completed by hand: focus re-enters at the other end, where a
 * browser coming back from its chrome would put it. Returns whether it did.
 */
export async function pressTabWrapping(page: Page, key: 'Tab' | 'Shift+Tab'): Promise<boolean> {
  await page.evaluate(() => { (window as unknown as { __vpBefore?: Element | null }).__vpBefore = document.activeElement })
  await page.keyboard.press(key)
  const stayed = await page.evaluate(() =>
    document.activeElement === (window as unknown as { __vpBefore?: Element | null }).__vpBefore)
  if (!stayed || !(await tabEdge(page, key === 'Tab' ? 'last' : 'first')).focused) return false
  await tabEdge(page, key === 'Tab' ? 'first' : 'last', true)
  return true
}

/**
 * Press Tab (Shift+Tab with `reverse`) from the start (end) of the document and
 * record every stop until focus comes round again. The walk is how the SC 2.1.2
 * trap check, the SC 3.2.1 "nothing happens on focus" check and the SC 2.4.3
 * order check all see the page — one walk, three readings.
 */
export async function walkTabOrder(page: Page, { reverse = false, max = 200 } = {}): Promise<TabWalk> {
  await page.addStyleTag({ content: NO_TRANSITIONS_CSS })
  await focusDocumentEdge(page, reverse ? 'end' : 'start')
  await settledStep(page, reverse) // installs the focus recorder before the first press
  await page.evaluate(() => {
    const w = window as unknown as { __vpWalk?: { prev: Element | null; log: Element[] } }
    if (w.__vpWalk) { w.__vpWalk.prev = null; w.__vpWalk.log = [] }
  })
  const steps: TabStep[] = []
  for (let i = 0; i < max; i++) {
    const wrappedByHand = await pressTabWrapping(page, reverse ? 'Shift+Tab' : 'Tab')
    const step = await settledStep(page, reverse)
    if (wrappedByHand) {
      // Focus stayed on the edge stop (Playwright's Firefox) and was carried round
      // by hand: record the trip out through the document a browser makes there,
      // then take the stop it re-entered at like any other.
      steps.push({ ...step, id: null, what: 'document', landmark: 'none', dialogs: 0, focusins: 0, movedAfter: false, domOrder: true })
      step.domOrder = true
    }
    if (step.id === null) {
      steps.push(step)
      continue
    }
    const first = steps.findIndex((s) => s.id === step.id)
    if (first !== -1) {
      // Round the whole page means out through the document and back in; coming
      // back to a control without leaving the page is a loop, even the first one.
      const passedDocument = steps.slice(first).some((s) => s.id === null)
      if (passedDocument) return { steps, end: 'wrapped', loop: [] }
      // An engine may wrap from the last control straight to the first without
      // stopping on the document: a cycle through the page's last control is the wrap.
      const loop = steps.slice(first)
      const lastId = (await tabEdge(page, reverse ? 'first' : 'last')).id
      if (loop.some((s) => s.id === lastId)) return { steps, end: 'wrapped', loop: [] }
      return { steps, end: 'loop', loop }
    }
    // Back in from outside the page, focus belongs on the first stop again; a new
    // control here is one that jumps the queue (a positive tabindex).
    if (steps.length > 0 && steps[steps.length - 1].id === null) step.domOrder = false
    steps.push(step)
  }
  return { steps, end: 'limit', loop: [] }
}

export interface TrapVerdict {
  walk: TabWalk
  /** The standard key that got focus out of a loop, when there was one. */
  escapedBy: string | null
  /** The controls focus could not leave with Tab, Shift+Tab or Escape. Empty: no trap. */
  trapped: string[]
}

/**
 * SC 2.1.2 No Keyboard Trap. A walk that wraps the page is no trap. A walk that
 * circles a subset is one only if none of the standard exits — the opposite Tab
 * direction, then Escape — takes focus out of that subset. (ViberPit's Sessions
 * prompt is the reason the second half exists: Tab on an empty prompt enters
 * the session list and Tab in the list returns to it, by design; Shift+Tab
 * leaves. That is a documented model, not a trap — `shell/shortcuts.ts`.)
 */
export async function keyboardTrap(page: Page, { reverse = false, max = 200 } = {}): Promise<TrapVerdict> {
  const walk = await walkTabOrder(page, { reverse, max })
  if (walk.end === 'wrapped') return { walk, escapedBy: null, trapped: [] }
  const inLoop = new Set((walk.end === 'loop' ? walk.loop : walk.steps).map((s) => s.id))
  for (const key of [reverse ? 'Tab' : 'Shift+Tab', 'Escape'] as const) {
    // Out past the page's edge (`pressTabWrapping`) is out of the loop too.
    const leftPage = key === 'Escape' ? (await page.keyboard.press(key), false) : await pressTabWrapping(page, key)
    const step = await settledStep(page, reverse)
    if (leftPage || !inLoop.has(step.id)) return { walk, escapedBy: key, trapped: [] }
  }
  return { walk, escapedBy: null, trapped: (walk.end === 'loop' ? walk.loop : walk.steps).map((s) => s.what) }
}

/** SC 3.2.1 On Focus: every stop where receiving focus changed the URL, opened a dialog or moved focus on. */
export function onFocusChanges(walk: TabWalk, startUrl: string): string[] {
  return walk.steps.flatMap((s) => [
    ...(s.url !== startUrl ? [`${s.what}: focusing it navigated to ${s.url}`] : []),
    ...(s.dialogs > 0 ? [`${s.what}: focusing it opened a dialog`] : []),
    ...(s.focusins > 1 || s.movedAfter ? [`${s.what}: focus was moved again by script`] : []),
  ])
}

/** The landmarks a walk passes through, consecutive repeats folded — the SC 2.4.3 order evidence. */
export function landmarkSequence(walk: TabWalk): string[] {
  const seq: string[] = []
  for (const s of walk.steps) {
    if (s.id === null) continue
    if (seq[seq.length - 1] !== s.landmark) seq.push(s.landmark)
  }
  return seq
}

/** SC 2.4.3: `tabindex` above 0 reorders focus away from the DOM, and from what the reader sees. */
export async function positiveTabindex(page: Page): Promise<string[]> {
  return page.evaluate(() => [...document.querySelectorAll<HTMLElement>('[tabindex]')]
    .filter((el) => el.tabIndex > 0)
    .map((el) => `${el.tagName.toLowerCase()} "${(el.getAttribute('aria-label') ?? el.textContent ?? '').trim().slice(0, 40)}" tabindex=${el.tabIndex}`))
}

/**
 * SC 3.2.2 On Input: change every checkbox, switch, radio and select inside
 * `root` from the keyboard's side (focus, then Space / a new option) and report
 * any change that navigated, opened a dialog or took focus away from the control.
 * Returns the number of controls changed so a page with none cannot pass vacuously.
 */
export async function onInputChanges(page: Page, root = 'main'): Promise<{ changed: number; offenders: string[] }> {
  const controls = page.locator(`${root} :is(input[type=checkbox], input[type=radio], [role=switch], [role=checkbox], [role=radio], select)`)
  const offenders: string[] = []
  let changed = 0
  const count = await controls.count()
  for (let i = 0; i < count; i++) {
    const control = controls.nth(i)
    if (!(await control.isVisible()) || !(await control.isEnabled())) continue
    const what = await control.evaluate((el) => `${el.tagName.toLowerCase()} "${(el.getAttribute('aria-label') ?? el.closest('label')?.textContent ?? el.id).trim().slice(0, 40)}"`)
    const before = { url: page.url(), dialogs: await page.locator('[role=dialog], [role=alertdialog]').count() }
    await control.focus()
    const isSelect = await control.evaluate((el) => el instanceof HTMLSelectElement)
    if (isSelect) {
      const next = await control.evaluate((el) => {
        const s = el as HTMLSelectElement
        const other = [...s.options].find((o) => !o.disabled && o.value !== s.value)
        return other ? other.value : null
      })
      if (next === null) continue
      await control.selectOption(next)
    } else {
      await page.keyboard.press('Space')
    }
    changed++
    await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))))
    await page.waitForTimeout(50)
    if (page.url() !== before.url) offenders.push(`${what}: changing it navigated to ${new URL(page.url()).pathname}`)
    if (await page.locator('[role=dialog], [role=alertdialog]').count() > before.dialogs) offenders.push(`${what}: changing it opened a dialog`)
    if (!(await control.evaluate((el) => el === document.activeElement))) offenders.push(`${what}: changing it moved focus`)
    if (page.url() !== before.url) await page.goBack()
  }
  return { changed, offenders }
}

// ── Forced colours: SC 1.4.11 / D7 — no control disappears ───────────────────

const INTERACTIVE = 'a[href], button, input:not([type=hidden]), select, textarea, summary, '
  + '[role=button], [role=link], [role=tab], [role=switch], [role=checkbox], [role=radio], [role=menuitem], [role=option], '
  + '[tabindex]:not([tabindex="-1"])'

/**
 * Mark every control the reader can currently see (`data-vp-visible`), so the
 * same set can be checked again after a mode switch: a control that was on
 * screen before forced colours must still be on screen, and still painted, after.
 */
export async function markVisibleControls(page: Page): Promise<number> {
  return page.evaluate((selector) => {
    let n = 0
    for (const el of document.querySelectorAll<HTMLElement>(selector)) {
      el.removeAttribute('data-vp-visible')
      if (el.closest('[aria-hidden="true"], [inert]')) continue
      const box = el.getBoundingClientRect()
      if (box.width <= 1 || box.height <= 1) continue // not rendered, or visually-hidden
      if (getComputedStyle(el).visibility !== 'visible') continue
      let opacity = 1
      for (let p: HTMLElement | null = el; p; p = p.parentElement) opacity *= parseFloat(getComputedStyle(p).opacity)
      if (opacity < 0.1) continue
      el.setAttribute('data-vp-visible', String(n++))
    }
    return n
  }, INTERACTIVE)
}

/**
 * Marked controls that no longer paint anything a reader could see: no box, a
 * transparent ancestor, or nothing drawn — no text or icon in an opaque colour,
 * no border, no outline and not a UA-drawn native widget.
 */
export async function vanishedControls(page: Page): Promise<string[]> {
  return page.evaluate(() => {
    const alpha = (c: string) => {
      if (c === 'transparent') return 0
      const m = c.match(/rgba?\(([^)]+)\)/)
      if (!m) return 1
      const parts = m[1].split(/[ ,/]+/).filter(Boolean)
      return parts.length > 3 ? parseFloat(parts[3]) : 1
    }
    const offenders: string[] = []
    for (const el of document.querySelectorAll<HTMLElement>('[data-vp-visible]')) {
      const name = `${el.tagName.toLowerCase()} "${(el.getAttribute('aria-label') ?? el.textContent ?? '').trim().slice(0, 40)}"`
      const box = el.getBoundingClientRect()
      if (box.width <= 1 || box.height <= 1) { offenders.push(`${name}: no box`); continue }
      let opacity = 1
      for (let n: HTMLElement | null = el; n; n = n.parentElement) opacity *= parseFloat(getComputedStyle(n).opacity)
      const s = getComputedStyle(el)
      if (opacity < 0.1 || s.visibility !== 'visible') { offenders.push(`${name}: transparent`); continue }
      const native = (el instanceof HTMLInputElement || el instanceof HTMLSelectElement || el instanceof HTMLTextAreaElement)
        && s.appearance !== 'none'
      const border = ['Top', 'Right', 'Bottom', 'Left'].some((side) => {
        const st = s as unknown as Record<string, string>
        return parseFloat(st[`border${side}Width`]) > 0 && st[`border${side}Style`] !== 'none' && alpha(st[`border${side}Color`]) > 0
      })
      const outline = s.outlineStyle !== 'none' && parseFloat(s.outlineWidth) > 0 && alpha(s.outlineColor) > 0
      const content = (el.innerText.trim().length > 0 || [...el.querySelectorAll('svg, img')].some((g) => g.getBoundingClientRect().width > 1))
        && alpha(s.color) > 0
      if (!native && !border && !outline && !content) offenders.push(`${name}: nothing painted`)
    }
    return offenders
  })
}

// ── Safe areas: D3 — nothing under the notch or the home indicator ───────────

export interface SafeAreaInsets { top: number; right: number; bottom: number; left: number }

/** The notched-iPhone insets the D3 check uses (iPhone 14/15: 47pt notch, 34pt home indicator; 21pt in landscape). */
export const SAFE_AREA_PORTRAIT: SafeAreaInsets = { top: 47, right: 0, bottom: 34, left: 0 }
export const SAFE_AREA_LANDSCAPE: SafeAreaInsets = { top: 0, right: 47, bottom: 21, left: 47 }

/**
 * Controls whose VISIBLE part (the box clipped by every scrolling or clipping
 * ancestor) reaches into a safe-area band. Content clipped away inside a scroll
 * pane is not on screen, so it is not under the notch either; nor is content a
 * pane can still scroll out of the band. A scroll pane itself is a container
 * whose content may run full-bleed, so it is not a control here.
 */
export async function controlsInSafeAreaBands(page: Page, insets: SafeAreaInsets): Promise<string[]> {
  return page.evaluate(({ selector, inset }) => {
    const w = document.documentElement.clientWidth
    const h = document.documentElement.clientHeight
    const scrolls = (s: CSSStyleDeclaration, axis: 'X' | 'Y') =>
      s[`overflow${axis}`] === 'auto' || s[`overflow${axis}`] === 'scroll'
    const offenders: string[] = []
    for (const el of document.querySelectorAll<HTMLElement>(selector)) {
      if (el.closest('[aria-hidden="true"], [inert]')) continue
      const own = getComputedStyle(el)
      if (own.visibility !== 'visible') continue
      if ((scrolls(own, 'Y') && el.scrollHeight > el.clientHeight) || (scrolls(own, 'X') && el.scrollWidth > el.clientWidth)) continue
      // A focusable pane that holds other controls is their container, not a target.
      if (el.querySelector(selector)) continue
      const r = el.getBoundingClientRect()
      let [left, top, right, bottom] = [r.left, r.top, r.right, r.bottom]
      // How far the nearest scrolling ancestors could still move this control.
      let room = { up: 0, down: 0, left: 0, right: 0 }
      for (let n = el.parentElement; n && n !== document.body; n = n.parentElement) {
        const s = getComputedStyle(n)
        if (s.overflowX === 'visible' && s.overflowY === 'visible') continue
        const c = n.getBoundingClientRect()
        left = Math.max(left, c.left); top = Math.max(top, c.top)
        right = Math.min(right, c.right); bottom = Math.min(bottom, c.bottom)
        if (scrolls(s, 'Y')) {
          room = { ...room, up: room.up + n.scrollTop, down: room.down + n.scrollHeight - n.clientHeight - n.scrollTop }
        }
        if (scrolls(s, 'X')) {
          room = { ...room, left: room.left + n.scrollLeft, right: room.right + n.scrollWidth - n.clientWidth - n.scrollLeft }
        }
      }
      if (right - left <= 1 || bottom - top <= 1) continue
      const bands = [
        inset.top > 0 && top < inset.top - 1 && room.up < 1 && 'top (notch)',
        inset.bottom > 0 && bottom > h - inset.bottom + 1 && room.down < 1 && 'bottom (home indicator)',
        inset.left > 0 && left < inset.left - 1 && room.left < 1 && 'left',
        inset.right > 0 && right > w - inset.right + 1 && room.right < 1 && 'right',
      ].filter(Boolean)
      if (bands.length) {
        const name = (el.getAttribute('aria-label') ?? el.textContent ?? '').trim().slice(0, 40)
        offenders.push(`${el.tagName.toLowerCase()} "${name}" in the ${bands.join(', ')} inset at ${Math.round(left)},${Math.round(top)}..${Math.round(right)},${Math.round(bottom)}`)
      }
    }
    return offenders
  }, { selector: INTERACTIVE, inset: insets })
}

/**
 * Controls cut off by a container that cannot scroll — `overflow: hidden`/`clip`
 * (the shell's `html, body` included), so no pointer, scroll or keyboard focus
 * can bring the hidden part on screen. A control merely scrolled out of a
 * scrolling pane is reachable, and is not reported.
 */
export async function controlsClippedAway(page: Page): Promise<string[]> {
  return page.evaluate((selector) => {
    const vw = document.documentElement.clientWidth
    const vh = document.documentElement.clientHeight
    const offenders: string[] = []
    for (const el of document.querySelectorAll<HTMLElement>(selector)) {
      if (el.closest('[aria-hidden="true"], [inert]')) continue
      if (getComputedStyle(el).visibility !== 'visible') continue
      const r = el.getBoundingClientRect()
      if (r.width <= 1 || r.height <= 1) continue // not rendered, or visually-hidden
      let [left, top, right, bottom] = [r.left, r.top, r.right, r.bottom]
      // Clip by every non-scrolling container up to the first scroll pane — the pane
      // can bring the rest on screen; one that cannot scroll hides it for good.
      let inScrollPane = false
      for (let n = el.parentElement; n; n = n.parentElement) {
        const s = getComputedStyle(n)
        if (s.overflowX === 'visible' && s.overflowY === 'visible') continue
        if (['auto', 'scroll'].includes(s.overflowX) || ['auto', 'scroll'].includes(s.overflowY)) { inScrollPane = true; break }
        const c = n === document.documentElement ? { left: 0, top: 0, right: vw, bottom: vh } : n.getBoundingClientRect()
        left = Math.max(left, c.left); top = Math.max(top, c.top)
        right = Math.min(right, c.right); bottom = Math.min(bottom, c.bottom)
      }
      if (!inScrollPane) { left = Math.max(left, 0); top = Math.max(top, 0); right = Math.min(right, vw); bottom = Math.min(bottom, vh) }
      const shownArea = Math.max(0, right - left) * Math.max(0, bottom - top)
      if (shownArea < r.width * r.height * 0.5) {
        const name = (el.getAttribute('aria-label') ?? el.textContent ?? '').trim().slice(0, 40)
        offenders.push(`${el.tagName.toLowerCase()} "${name}" is ${shownArea === 0 ? 'wholly' : 'mostly'} cut off at ${Math.round(r.left)},${Math.round(r.top)}..${Math.round(r.right)},${Math.round(r.bottom)}`)
      }
    }
    return offenders
  }, INTERACTIVE)
}
