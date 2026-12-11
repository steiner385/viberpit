/**
 * #1416 — the part of the WCAG 2.2 AA device / assistive-technology protocol
 * (`docs/audits/wcag-2.2-aa-conformance.md` §3) a browser can be made to stand in
 * for, on the seeded backend:
 *
 *   D1 rotation mid-task (SC 1.3.4) · D2 a software keyboard taking half the
 *   screen (SC 2.4.11) · D3 notch and home-indicator insets · D7 forced colours,
 *   light AND dark · D8 a hardware keyboard on a phone (J1, J7) · J8 losing the
 *   connection — and, per top-level route, SC 2.1.2 No Keyboard Trap, SC 3.2.1
 *   On Focus, SC 2.4.3 Focus Order and SC 3.2.2 On Input.
 *
 * What emulation leaves open is said beside each block and in the audit doc: a
 * resized viewport is Android's keyboard (`interactive-widget=resizes-content`),
 * not iOS's, which overlays the visual viewport; a CDP inset is the notch's
 * geometry, not the rounded corners; a synthetic key press is not a Bluetooth
 * keyboard's focus model on iOS. None of this replaces §3's people.
 *
 * Every check has a seeded defect in "These device checks can fail" below.
 */
import { test, expect, type Locator, type Page, type TestInfo } from '@playwright/test'
import {
  controlsClippedAway, controlsInSafeAreaBands, focusDocumentEdge, focusEscapes, focusedPlacement, keyboardTrap, landmarkSequence,
  markVisibleControls, NO_TRANSITIONS_CSS, onFocusChanges, pressTabWrapping, onInputChanges, positiveTabindex, SAFE_AREA_LANDSCAPE, SAFE_AREA_PORTRAIT,
  vanishedControls, walkFocus, walkTabOrder, type SafeAreaInsets,
} from '../support/adaptations'
import { publishEvidence } from '../support/evidence'
import { expectInViewport } from '../support/geometry'
import { openSeededRoute, openSeededSession, ROUTES, SEEDED_SESSION, type Route } from '../support/routes'

const PHONE = { width: 390, height: 844 }
const PHONE_LANDSCAPE = { width: 844, height: 390 }
/** 390×844 with a software keyboard up: Android resizes the layout viewport to what is left. */
const PHONE_KEYBOARD_UP = { width: 390, height: 420 }
const DESKTOP = { width: 1280, height: 800 }

/**
 * A phone: touch, and the mobile viewport where the engine has one. Firefox
 * rejects `isMobile` outright, so it runs the same checks with touch only.
 */
const phone = {
  viewport: PHONE,
  hasTouch: true,
  isMobile: async ({ browserName }: { browserName: string }, provide: (v: boolean) => Promise<void>) => {
    await provide(browserName !== 'firefox')
  },
}

const composer = (page: Page) => page.getByRole('textbox', { name: 'Message', exact: true })
const newSessionPrompt = (page: Page) => page.getByRole('textbox', { name: 'New session prompt', exact: true })
/** The page's own title — what must stay above a software keyboard (the shell's top bar sheds itself under `short:` by design). */
const pageTitle = (page: Page) => page.getByRole('heading', { level: 1 })

const shot = async (page: Page) => page.screenshot({ animations: 'disabled' })

// ── D1 — rotation mid-task (SC 1.3.4) ─────────────────────────────────────────

test.describe('D1 rotation mid-task keeps the draft and the focus (SC 1.3.4)', () => {
  test.use(phone)

  const rotateAndBack = async (page: Page, field: Locator, draft: string) => {
    await field.click()
    await page.keyboard.type(draft)
    for (const size of [PHONE_LANDSCAPE, PHONE]) {
      await page.setViewportSize(size)
      await expect(field, `draft after rotating to ${size.width}×${size.height}`).toHaveValue(draft)
      await expect(field, `focus after rotating to ${size.width}×${size.height}`).toBeFocused()
      await expectInViewport(page, field, 'the composer')
    }
  }

  test('J3: an open session’s composer', async ({ page }) => {
    await openSeededSession(page)
    await rotateAndBack(page, composer(page), 'half-written reply')
  })

  test('J2: the new-session prompt', async ({ page }) => {
    await openSeededRoute(page, ROUTES[0])
    await rotateAndBack(page, newSessionPrompt(page), 'start a session for')
  })
})

// ── D2 — software keyboard (SC 2.4.11) ────────────────────────────────────────

test.describe('D2 software keyboard: the focused field stays visible and uncovered (SC 2.4.11)', () => {
  // Emulates Android: `index.html` asks for `interactive-widget=resizes-content`, so
  // the keyboard shrinks the layout viewport. iOS Safari overlays the visual viewport
  // instead — that half stays a device check.
  test.use(phone)

  test('the composer, focused before the keyboard opens', async ({ page }, testInfo) => {
    await openSeededSession(page)
    await composer(page).click()
    await page.setViewportSize(PHONE_KEYBOARD_UP)
    const placed = await focusedPlacement(page)
    expect(placed?.what).toBe('textarea "Message"')
    expect(placed?.inViewport, 'the composer is pushed off-screen by the keyboard').toBe(true)
    expect(placed?.obscured, 'the composer is covered with the keyboard up').toBe(false)
    await expectInViewport(page, page.locator('[data-region="session.header"]'), 'the session header')
    await expectInViewport(page, pageTitle(page), 'the session title')
    await publishEvidence(testInfo, 'composer-keyboard-up.png', await shot(page), 'image/png')
  })

  for (const route of [ROUTES[4], { path: '/settings/sessions', name: 'Settings › Sessions' }] as const) {
    test(`${route.name}: every field, focused with the keyboard up`, async ({ page }, testInfo) => {
      await openSeededRoute(page, route)
      await page.setViewportSize(PHONE_KEYBOARD_UP)
      // Every stop, keyboard up: none covered by the dock or the bottom bar (SC 2.4.11).
      const stops = await walkFocus(page)
      expect(stops.length, 'no tab stops reached').toBeGreaterThan(3)
      expect(stops.filter((s) => s.obscured).map((s) => s.what), 'focused controls covered or off-screen with the keyboard up').toEqual([])
      // Each field that raises a keyboard, focused the way a tap focuses it: the field
      // on screen and uncovered, and the page title still above it.
      const fields = page.locator('main :is(input:not([type=checkbox], [type=radio], [type=file]), textarea, select)')
      const report: string[] = []
      for (let i = 0; i < await fields.count(); i++) {
        if (!(await fields.nth(i).isVisible())) continue
        await fields.nth(i).focus()
        const placed = await focusedPlacement(page)
        expect(placed?.obscured, `${placed?.what} covered with the keyboard up`).toBe(false)
        await expectInViewport(page, pageTitle(page), `the page title, with ${placed?.what} focused`)
        report.push(`${placed?.what}: on screen, title visible`)
      }
      expect(report.length, 'no keyboard-raising fields on the page').toBeGreaterThan(0)
      await publishEvidence(testInfo, `${route.name}-keyboard-up.txt`, report.join('\n'), 'text/plain')
    })
  }
})

// ── D3 — safe areas ───────────────────────────────────────────────────────────

test.describe('D3 safe areas: the shell opts in to the notch insets', () => {
  // Every engine: without `viewport-fit=cover` iOS letterboxes the page and every
  // `env(safe-area-inset-*)` in the shell reads 0 — the layout below would be untested.
  test('the viewport asks for viewport-fit=cover', async ({ page }) => {
    await openSeededSession(page)
    expect(await page.locator('meta[name="viewport"]').getAttribute('content')).toContain('viewport-fit=cover')
  })
})

test.describe('D3 safe areas: no control under the notch or the home indicator', () => {
  // `Emulation.setSafeAreaInsetsOverride` is Chromium's (CDP); Firefox and WebKit have
  // no way to set `env(safe-area-inset-*)` from a test. Rounded corners are not insets.
  test.skip(({ browserName }) => browserName !== 'chromium', 'safe-area inset emulation is a Chromium CDP feature')
  test.use(phone)

  const withInsets = async (page: Page, insets: SafeAreaInsets) => {
    const cdp = await page.context().newCDPSession(page)
    await cdp.send('Emulation.setSafeAreaInsetsOverride' as never, { insets } as never)
    // The override is live: the CSS environment now reports it.
    await expect.poll(() => page.evaluate(() => {
      const probe = document.createElement('div')
      probe.style.paddingTop = 'env(safe-area-inset-top)'
      probe.style.paddingLeft = 'env(safe-area-inset-left)'
      document.body.append(probe)
      const s = getComputedStyle(probe)
      const read = `${s.paddingTop} ${s.paddingLeft}`
      probe.remove()
      return read
    })).toBe(`${insets.top}px ${insets.left}px`)
  }

  const pages = [...ROUTES, SEEDED_SESSION] as const
  for (const [orientation, size, insets] of [
    ['portrait', PHONE, SAFE_AREA_PORTRAIT],
    ['landscape', PHONE_LANDSCAPE, SAFE_AREA_LANDSCAPE],
  ] as const) {
    for (const route of pages) {
      test(`${route.name}, ${orientation}`, async ({ page }, testInfo) => {
        await page.setViewportSize(size)
        if (route === SEEDED_SESSION) await openSeededSession(page)
        else await openSeededRoute(page, route)
        await withInsets(page, insets)
        expect(await controlsInSafeAreaBands(page, insets), 'controls under the notch or the home indicator').toEqual([])
        expect(await controlsClippedAway(page), 'controls cut off where nothing scrolls them back').toEqual([])
        await publishEvidence(testInfo, `${route.name}-${orientation}-insets.png`, await shot(page), 'image/png')
      })
    }
  }

  test('a control under the notch is reported', async ({ page }) => {
    await openSeededRoute(page, ROUTES[1])
    await withInsets(page, SAFE_AREA_PORTRAIT)
    expect(await controlsInSafeAreaBands(page, SAFE_AREA_PORTRAIT)).toEqual([])
    await page.evaluate(() => {
      const b = document.createElement('button')
      b.textContent = 'Seeded under the notch'
      b.style.cssText = 'position:fixed;top:4px;left:120px;width:120px;height:32px;z-index:99'
      document.body.append(b)
    })
    expect((await controlsInSafeAreaBands(page, SAFE_AREA_PORTRAIT)).join('\n')).toContain('Seeded under the notch')
  })

  test('a control cut off by a container that cannot scroll is reported', async ({ page }) => {
    await openSeededRoute(page, ROUTES[1])
    expect(await controlsClippedAway(page)).toEqual([])
    await page.evaluate(() => {
      const box = document.createElement('div')
      box.style.cssText = 'position:fixed;top:200px;left:100px;width:120px;height:40px;overflow:hidden'
      box.innerHTML = '<button style="margin-top:44px;height:40px">Seeded cut off</button>'
      document.body.append(box)
    })
    expect((await controlsClippedAway(page)).join('\n')).toContain('Seeded cut off')
  })
})

// ── D7 — forced colours, light and dark ───────────────────────────────────────

test.describe('D7 forced colours, light and dark: no control disappears, focus and "current" stay visible', () => {
  test.use({ viewport: DESKTOP })
  // WebKit has no forced-colors mode to emulate (as in wcag-adaptations.spec.ts).
  test.skip(({ browserName }) => browserName === 'webkit', 'forced-colors is not implemented in WebKit')

  for (const scheme of ['light', 'dark'] as const) {
    for (const route of ROUTES) {
      test(`${route.name}, ${scheme}`, async ({ page }, testInfo) => {
        await openSeededRoute(page, route)
        await page.emulateMedia({ colorScheme: scheme, reducedMotion: 'reduce' })
        await page.addStyleTag({ content: NO_TRANSITIONS_CSS })
        const marked = await markVisibleControls(page)
        expect(marked, 'no visible controls to check').toBeGreaterThan(3)
        await page.emulateMedia({ forcedColors: 'active', colorScheme: scheme, reducedMotion: 'reduce' })
        expect(await vanishedControls(page), 'controls visible before forced colours and gone in them').toEqual([])

        const current = page.getByRole('navigation', { name: 'Sections', exact: true }).locator('[aria-current="page"]')
        await expect(current).toHaveCount(1)
        expect(await current.evaluate((el) => getComputedStyle(el).outlineStyle), 'current section marker').toBe('solid')

        // The light scheme's focus walk is the adaptation gate's; this adds the dark one.
        if (scheme === 'dark') {
          const stops = await walkFocus(page)
          expect(stops.length, 'no tab stops reached').toBeGreaterThan(0)
          expect(stops.filter((s) => !s.hasOutline).map((s) => s.what), 'tab stops with no outline in dark forced colours').toEqual([])
        }
        await publishEvidence(testInfo, `${route.name}-forced-${scheme}.png`, await shot(page), 'image/png')
      })
    }

    test(`the selected session tab is marked, ${scheme}`, async ({ page }) => {
      await page.setViewportSize(PHONE) // the Details tab exists only on a pane too narrow for the rail
      await openSeededSession(page)
      await page.addStyleTag({ content: NO_TRANSITIONS_CSS }) // `transition-colors`: read the end state
      await page.emulateMedia({ forcedColors: 'active', colorScheme: scheme, reducedMotion: 'reduce' })
      const tabs = page.getByRole('tablist', { name: 'Session view' }).getByRole('tab')
      expect(await tabs.count()).toBeGreaterThan(1)
      // Selection is marked by an underline that is THERE, not by its hue: every
      // unselected tab's underline is the page's own Canvas colour.
      const canvas = await page.evaluate(() => {
        const probe = document.createElement('div')
        probe.style.color = 'Canvas'
        document.body.append(probe)
        const c = getComputedStyle(probe).color
        probe.remove()
        return c
      })
      const underline = (tab: Locator) => tab.evaluate((el) => getComputedStyle(el).borderBottomColor)
      expect(await underline(tabs.and(page.locator('[aria-selected="true"]'))), 'the selected tab has no underline').not.toBe(canvas)
      for (const tab of await tabs.and(page.locator('[aria-selected="false"]')).all()) {
        expect(await underline(tab), 'an unselected tab is underlined like the selected one').toBe(canvas)
      }
    })
  }
})

// ── D8 — a hardware keyboard on a phone (J1, J7) ──────────────────────────────

/** Press `key` until `target` has focus, round the page's edges as a browser does; fail after `max` presses. */
async function pressUntilFocused(page: Page, target: Locator, key: 'Tab' | 'Shift+Tab', max = 80): Promise<void> {
  for (let i = 0; i < max; i++) {
    if (await target.evaluate((el) => el === document.activeElement)) return
    await pressTabWrapping(page, key)
  }
  throw new Error(`${key} never reached ${target}`)
}

test.describe('D8 hardware keyboard on a phone', () => {
  test.use(phone)

  test('J1: every section by keyboard alone — each lands titled, with one h1, focus kept', async ({ page }, testInfo) => {
    await openSeededRoute(page, ROUTES[0])
    const sections = page.getByRole('navigation', { name: 'Sections', exact: true })
    const journey: string[] = []
    // Each section announces its title and names itself with a heading. On a phone a
    // list section (Sessions, Delivery) shows its list INSTEAD of its page (PageHost
    // `pageHidden`), so the visible heading there is the list landmark's h2 and the
    // page's h1 is out of the tree with the page — recorded, not failed.
    const land = async (name: string) => {
      await expect(page).toHaveTitle(new RegExp(`${name} — ViberPit$`))
      const h1 = page.getByRole('heading', { level: 1 })
      const listHeading = page.getByRole('complementary', { name }).getByRole('heading', { name, exact: true })
      await expect(h1.or(listHeading).first()).toBeAttached()
      const h1s = await h1.count()
      expect(h1s, `${name}: more than one h1`).toBeLessThanOrEqual(1)
      expect(await page.evaluate(() => document.activeElement !== document.body), `focus dropped to the page after opening ${name}`).toBe(true)
      const heading = h1s === 1 ? `h1 "${await h1.textContent()}"` : `list h2 "${await listHeading.textContent()}" (no h1 on screen)`
      journey.push(`${new URL(page.url()).pathname} — ${await page.title()} — ${heading}`)
    }
    // From the Sessions prompt, Tab enters the session list (list mode); the way on
    // to the section bar is Shift+Tab, round the top of the page.
    for (const [name, key] of [['Pipeline', 'Shift+Tab'], ['Roadmap', 'Tab'], ['Delivery', 'Tab']] as const) {
      await pressUntilFocused(page, sections.getByRole('link', { name, exact: true }), key)
      await page.keyboard.press('Enter')
      await land(name)
    }
    // Settings lives behind More on a phone: a sheet, opened and walked by keyboard.
    const more = sections.getByRole('button', { name: 'More', exact: true })
    await pressUntilFocused(page, more, 'Tab')
    await page.keyboard.press('Enter')
    const sheet = page.getByRole('dialog')
    await expect(sheet).toBeVisible()
    await pressUntilFocused(page, sheet.getByRole('link', { name: 'Settings' }), 'Tab', 10)
    await page.keyboard.press('Enter')
    await land('Settings')
    await pressUntilFocused(page, sections.getByRole('link', { name: /^\d*Sessions/ }), 'Tab', 200)
    await page.keyboard.press('Enter')
    await land('Sessions')
    await publishEvidence(testInfo, 'j1-journey.txt', journey.join('\n'), 'text/plain')
  })

  test('J7: a dialog — focus moves in, Tab and Shift+Tab stay in, Escape closes, focus returns', async ({ page }) => {
    await openSeededRoute(page, ROUTES[1])
    const trigger = page.getByRole('button', { name: 'Help', exact: true })
    await pressUntilFocused(page, trigger, 'Tab')
    await page.keyboard.press('Enter')
    const dialog = page.getByRole('dialog')
    await expect(dialog).toBeVisible()
    expect(await dialog.evaluate((d) => d.contains(document.activeElement)), 'focus did not move into the dialog').toBe(true)
    expect(await focusEscapes(page, dialog, 'Tab')).toEqual([])
    expect(await focusEscapes(page, dialog, 'Shift+Tab')).toEqual([])
    await page.keyboard.press('Escape')
    await expect(dialog).toHaveCount(0)
    await expect(trigger).toBeFocused()
  })

  test('J7: a menu — focus moves in, arrows move within, Escape closes, focus returns', async ({ page }) => {
    await openSeededSession(page)
    const trigger = page.getByRole('button', { name: 'More session actions', exact: true })
    await pressUntilFocused(page, trigger, 'Tab')
    await page.keyboard.press('Enter')
    const menu = page.getByRole('menu')
    await expect(menu).toBeVisible()
    expect(await menu.evaluate((m) => m.contains(document.activeElement)), 'focus did not move into the menu').toBe(true)
    const first = await page.evaluate(() => document.activeElement?.textContent)
    await page.keyboard.press('ArrowDown')
    expect(await menu.evaluate((m) => m.contains(document.activeElement))).toBe(true)
    expect(await page.evaluate(() => document.activeElement?.textContent), 'ArrowDown did not move within the menu').not.toBe(first)
    await page.keyboard.press('Escape')
    await expect(menu).toHaveCount(0)
    await expect(trigger).toBeFocused()
  })

  test('J7: the More sheet returns focus to More on Escape', async ({ page }) => {
    await openSeededRoute(page, ROUTES[1])
    const more = page.getByRole('navigation', { name: 'Sections', exact: true }).getByRole('button', { name: 'More', exact: true })
    await pressUntilFocused(page, more, 'Tab')
    await page.keyboard.press('Enter')
    const sheet = page.getByRole('dialog')
    await expect(sheet).toBeVisible()
    expect(await focusEscapes(page, sheet, 'Tab')).toEqual([])
    await page.keyboard.press('Escape')
    await expect(sheet).toHaveCount(0)
    await expect(more).toBeFocused()
  })
})

// ── SC 2.1.2, 3.2.1, 2.4.3 — the whole tab order of every route ───────────────

/**
 * How each route's forward walk ends, pinned: `wrapped` round the whole page, or
 * a loop and the standard key that leaves it. Sessions' loop is list mode — Tab
 * on an empty prompt enters the session list, Tab in the list returns to the
 * prompt (`DispatchBar`, `shell/shortcuts.ts` `compose.enterList` / `list.exit`);
 * Shift+Tab leaves both. A change to any of these is a change to keyboard
 * behaviour, and should be seen.
 */
const FORWARD_END: Record<Route['name'], string> = {
  Sessions: 'loop, left by Shift+Tab',
  Pipeline: 'wrapped',
  Roadmap: 'wrapped',
  Delivery: 'wrapped',
  Settings: 'wrapped',
}

/**
 * The landmarks the forward walk passes through, in order — pinned per route and
 * viewport (SC 2.4.3). Each reads in the order the page is laid out: on a desktop
 * the Sections rail (left), the list column, then the page; on a phone the top
 * bar, the list or the page, then the Sections bar at the bottom. Sessions ends
 * back in its list — that is list mode, the loop pinned in `FORWARD_END`. A list
 * screen's own landmarks (scope nav, search) name the innermost one. Delivery
 * opens on its Jobs view, whose `Jobs | All engines` segment stands where the
 * engine list's search does (#3738).
 */
const SECTIONS = 'navigation "Sections"'
const LANDMARK_ORDER: Record<'desktop' | 'phone', Record<Route['name'], string[]>> = {
  desktop: {
    Sessions: [SECTIONS, 'navigation "Session scope"', 'search', 'complementary "Sessions"', 'main', 'complementary "Sessions"'],
    Pipeline: [SECTIONS, 'main'],
    Roadmap: [SECTIONS, 'navigation "Roadmap scope"', 'search', 'complementary "Roadmap"', 'main'],
    Delivery: [SECTIONS, 'navigation "Delivery scope"', 'navigation "Automations view"', 'complementary "Delivery"', 'main'],
    Settings: [SECTIONS, 'navigation "Settings sections"', 'main', 'region "General"', 'region "Always-allow rules"'],
  },
  phone: {
    Sessions: ['banner', 'navigation "Session scope"', 'search', 'complementary "Sessions"', 'main', 'complementary "Sessions"'],
    Pipeline: ['banner', 'main', SECTIONS],
    Roadmap: ['banner', 'main', SECTIONS],
    Delivery: ['banner', 'navigation "Delivery scope"', 'navigation "Automations view"', 'complementary "Delivery"', SECTIONS],
    Settings: ['banner', 'main', 'region "General"', 'region "Always-allow rules"', SECTIONS],
  },
}

const describeEnd = (v: { walk: { end: string }; escapedBy: string | null }) =>
  v.walk.end === 'wrapped' ? 'wrapped' : `${v.walk.end}, left by ${v.escapedBy ?? 'nothing'}`

async function keyboardOrderEvidence(testInfo: TestInfo, name: string, body: unknown) {
  await publishEvidence(testInfo, `${name}-tab-order.json`, JSON.stringify(body, null, 2), 'application/json')
}

for (const [vp, use] of [['desktop', { viewport: DESKTOP }], ['phone', phone]] as const) {
  test.describe(`Keyboard order on every route, ${vp} (SC 2.1.2, 3.2.1, 2.4.3)`, () => {
    test.use(use)

    for (const route of ROUTES) {
      test(`${route.name}: no trap, nothing happens on focus, order follows the page`, async ({ page }, testInfo) => {
        await openSeededRoute(page, route)
        const startUrl = new URL(page.url()).pathname + new URL(page.url()).search
        expect(await positiveTabindex(page), 'tabindex > 0 reorders focus away from the page').toEqual([])

        const forward = await keyboardTrap(page)
        expect(forward.trapped, 'Tab: focus cannot leave these with Tab, Shift+Tab or Escape').toEqual([])
        expect(describeEnd(forward)).toBe(FORWARD_END[route.name])
        expect(onFocusChanges(forward.walk, startUrl), 'focusing a control changed the context').toEqual([])
        // Out of DOM order only inside a loop that a standard key leaves (list mode).
        const loopIds = new Set(forward.walk.loop.map((s) => s.id))
        expect(forward.walk.steps.filter((s) => !s.domOrder && !loopIds.has(s.id)).map((s) => s.what),
          'Tab went against the DOM order').toEqual([])
        const landmarks = landmarkSequence(forward.walk)
        expect(landmarks).toEqual(LANDMARK_ORDER[vp][route.name])

        const backward = await keyboardTrap(page, { reverse: true })
        expect(backward.trapped, 'Shift+Tab: focus cannot leave these').toEqual([])
        expect(onFocusChanges(backward.walk, startUrl), 'focusing a control changed the context').toEqual([])
        const backLoop = new Set(backward.walk.loop.map((s) => s.id))
        expect(backward.walk.steps.filter((s) => !s.domOrder && !backLoop.has(s.id)).map((s) => s.what),
          'Shift+Tab went against the DOM order').toEqual([])

        await keyboardOrderEvidence(testInfo, `${route.name}-${vp}`, {
          forward: { end: describeEnd(forward), landmarks, stops: forward.walk.steps.map((s) => `${s.landmark} › ${s.what}`) },
          backward: { end: describeEnd(backward), stops: backward.walk.steps.map((s) => `${s.landmark} › ${s.what}`) },
        })
      })
    }
  })
}

// ── SC 3.2.2 — On Input, on every Settings page with a toggle or a choice ─────

/** The Settings pages whose seeded render has checkboxes, switches, radios or selects. */
const SETTINGS_WITH_INPUTS = ['general', 'appearance', 'sessions', 'plugins'] as const
const CHOICE_CONTROLS = 'input[type=checkbox], input[type=radio], [role=switch], select'

test.describe('Changing a setting changes nothing else (SC 3.2.2)', () => {
  test.use({ viewport: DESKTOP })

  for (const section of SETTINGS_WITH_INPUTS) {
    test(`/settings/${section}`, async ({ page }) => {
      await openSeededRoute(page, { path: `/settings/${section}` })
      // A section draws nothing until its query lands, and nothing says it is busy.
      await expect(page.locator(`main :is(${CHOICE_CONTROLS})`).first()).toBeVisible()
      const { changed, offenders } = await onInputChanges(page)
      expect(changed, 'no control was changed — the page has none, or the selector missed them').toBeGreaterThan(0)
      expect(offenders).toEqual([])
    })
  }
})

// ── J8 — losing the connection ────────────────────────────────────────────────

/** The live region (role=status/alert/log, or aria-live) that announces `target`, if any. */
async function liveRegionOf(target: Locator): Promise<string | null> {
  return target.evaluate((el) => {
    const region = el.closest('[role=status], [role=alert], [role=log], [aria-live]:not([aria-live="off"])')
    return region ? (region.getAttribute('role') ?? `aria-live=${region.getAttribute('aria-live')}`) : null
  })
}

test.describe('J8 the connection drops and comes back', () => {
  // The socket is closed from the routed server side and each reconnect refused — the
  // app's view of airplane mode. A real radio drop (and `context.setOffline`, which
  // Playwright does not apply to routed sockets) is a device check.
  test.use(phone)

  test('the outage and the recovery are announced; the composer keeps its draft', async ({ page }, testInfo) => {
    test.setTimeout(60_000)
    const socket = await openSeededSession(page)
    await composer(page).click()
    await page.keyboard.type('draft written before the outage')
    await socket.drop()

    const outage = page.getByText('Reconnecting…', { exact: true }).first()
    await expect(outage).toBeVisible({ timeout: 10_000 })
    expect(await liveRegionOf(outage), 'the outage notice is not in a live region').not.toBeNull()
    await expect(composer(page)).toHaveValue('draft written before the outage')
    // Held past the grace, the app-level banner joins it — also a live region.
    const banner = page.getByRole('status').filter({ hasText: 'Connection lost' })
    await expect(banner).toBeVisible({ timeout: 15_000 })
    await publishEvidence(testInfo, 'j8-outage.png', await shot(page), 'image/png')

    socket.restore()
    await expect(page.getByText('Reconnecting…', { exact: true })).toHaveCount(0, { timeout: 30_000 })
    await expect(banner).toHaveCount(0)
    await expect(composer(page)).toHaveValue('draft written before the outage')
  })
})

// ── The controls ──────────────────────────────────────────────────────────────

test.describe('These device checks can fail', () => {
  // A deliberate defect in the real, seeded app and an inverted expectation, as in
  // wcag-adaptations.spec.ts — green while proving each check bites.
  test.use({ viewport: DESKTOP })

  const seed = (page: Page, html: string) => page.evaluate((markup) => {
    const scratch = document.createElement('div')
    scratch.id = 'vp-seed'
    scratch.innerHTML = markup
    document.body.prepend(scratch)
  }, html)

  test('SC 2.1.2: a loop no standard key leaves is a trap; one Shift+Tab leaves is not', async ({ page }) => {
    await openSeededRoute(page, ROUTES[1])
    expect((await keyboardTrap(page)).trapped).toEqual([])
    await seed(page, '<button id="t1">Trap one</button><button id="t2">Trap two</button>')
    await page.evaluate(() => {
      for (const [a, b] of [['t1', 't2'], ['t2', 't1']]) {
        document.getElementById(a)?.addEventListener('keydown', (e) => {
          if (e.key === 'Tab' || e.key === 'Escape') { e.preventDefault(); document.getElementById(b)?.focus() }
        })
      }
    })
    const trapped = await keyboardTrap(page)
    expect(trapped.walk.end).toBe('loop')
    expect(trapped.trapped.join('\n')).toContain('Trap one')

    await page.reload()
    await expect(page.locator('#vp-seed')).toHaveCount(0)
    await seed(page, '<button id="l1">Loop one</button><button id="l2">Loop two</button>')
    await page.evaluate(() => {
      for (const [a, b] of [['l1', 'l2'], ['l2', 'l1']]) {
        document.getElementById(a)?.addEventListener('keydown', (e) => {
          if (e.key === 'Tab' && !e.shiftKey) { e.preventDefault(); document.getElementById(b)?.focus() }
        })
      }
    })
    const escapable = await keyboardTrap(page)
    expect(escapable.walk.end).toBe('loop')
    expect(escapable.trapped).toEqual([])
    expect(escapable.escapedBy).toBe('Shift+Tab')
  })

  test('SC 3.2.1: a control that navigates or moves focus when focused is reported', async ({ page }) => {
    await openSeededRoute(page, ROUTES[1])
    expect(onFocusChanges(await walkTabOrder(page), '/pipeline')).toEqual([])
    const cases = [
      { id: 'nav', label: 'Navigates on focus', expect: 'focusing it navigated to /elsewhere' },
      { id: 'mover', label: 'Moves focus', expect: 'focus was moved again by script' },
      { id: 'later', label: 'Moves focus later', expect: 'focus was moved again by script' },
    ]
    for (const c of cases) {
      await page.goto('/pipeline')
      await expect(page.getByRole('heading', { name: 'Pipeline', level: 1 })).toBeVisible()
      await seed(page, `<button id="${c.id}">${c.label}</button><button id="sink">Sink</button>`)
      await page.evaluate((id) => {
        const el = document.getElementById(id)
        const sink = () => document.getElementById('sink')?.focus()
        if (id === 'nav') el?.addEventListener('focus', () => history.pushState({}, '', '/elsewhere'))
        if (id === 'mover') el?.addEventListener('focus', sink)
        if (id === 'later') el?.addEventListener('focus', () => setTimeout(sink))
      }, c.id)
      const walk = await walkTabOrder(page, { max: 3 })
      expect(onFocusChanges(walk, '/pipeline').join('\n'), c.label).toContain(c.expect)
    }
  })

  test('SC 2.4.3: a positive tabindex is reported, and the walk sees it break DOM order', async ({ page }) => {
    await openSeededRoute(page, ROUTES[1])
    await page.evaluate(() => {
      const b = document.createElement('button')
      b.textContent = 'Jumps the queue'
      b.tabIndex = 2
      document.querySelector('main')?.append(b) // mid-document: before the Sections bar's stops
    })
    expect((await positiveTabindex(page)).join('\n')).toContain('Jumps the queue')
    // A positive tabindex is visited before every tabindex=0 stop: coming round
    // the page, focus lands on it instead of the first control.
    const walk = await walkTabOrder(page)
    const jumped = walk.steps.find((s) => s.what === 'button "Jumps the queue"')
    expect(jumped?.domOrder).toBe(false)
  })

  test('SC 3.2.2: a control that navigates or moves focus on change is reported', async ({ page }) => {
    await openSeededRoute(page, ROUTES[1])
    await seed(page,
      '<label><input type="checkbox" id="c1"> Moves focus on change</label><button id="away">Away</button>'
      + '<select id="s1" aria-label="Navigates on change"><option>a</option><option>b</option></select>')
    await page.evaluate(() => {
      document.getElementById('c1')?.addEventListener('change', () => document.getElementById('away')?.focus())
      document.getElementById('s1')?.addEventListener('change', () => history.pushState({}, '', '/elsewhere'))
    })
    const { changed, offenders } = await onInputChanges(page, '#vp-seed')
    expect(changed).toBe(2)
    expect(offenders.join('\n')).toContain('Moves focus on change')
    expect(offenders.join('\n')).toContain('"Navigates on change": changing it navigated to /elsewhere')
  })

  test('D7: a control that vanishes in forced colours is reported', async ({ page, browserName }) => {
    test.skip(browserName === 'webkit', 'forced-colors is not implemented in WebKit')
    await openSeededRoute(page, ROUTES[1])
    await seed(page, '<button id="ghost" style="border:0;background:none">Ghost</button><button id="fade">Fades</button>')
    await page.addStyleTag({ content: '@media (forced-colors: active) { #ghost { forced-color-adjust: none; color: transparent } #fade { opacity: 0 } }' })
    await markVisibleControls(page)
    await page.emulateMedia({ forcedColors: 'active', reducedMotion: 'reduce' })
    const gone = (await vanishedControls(page)).join('\n')
    expect(gone).toContain('button "Ghost": nothing painted')
    expect(gone).toContain('button "Fades": transparent')
  })

  test('D7: a current section with its forced-colours marker removed is told apart', async ({ page, browserName }) => {
    test.skip(browserName === 'webkit', 'forced-colors is not implemented in WebKit')
    await openSeededRoute(page, ROUTES[1])
    await page.emulateMedia({ forcedColors: 'active', reducedMotion: 'reduce' })
    await page.addStyleTag({ content: '[aria-current="page"] { outline: none !important }' })
    const current = page.getByRole('navigation', { name: 'Sections', exact: true }).locator('[aria-current="page"]')
    expect(await current.evaluate((el) => getComputedStyle(el).outlineStyle)).toBe('none')
  })

  test('J7: a dialog that does not hold focus is reported', async ({ page }) => {
    await openSeededRoute(page, ROUTES[1])
    await seed(page, '<div role="dialog" aria-label="Leaky"><button>Inside</button></div>')
    const dialog = page.getByRole('dialog', { name: 'Leaky' })
    await dialog.getByRole('button').focus()
    expect(await focusEscapes(page, dialog, 'Tab', 2)).not.toEqual([])
  })

  test('D1/D2: a resize that blurs or covers the composer is seen', async ({ page }) => {
    await page.setViewportSize(PHONE)
    await openSeededSession(page)
    await page.evaluate(() => {
      const blur = () => (document.activeElement as HTMLElement | null)?.blur()
      ;(window as unknown as { __vpBlur: () => void }).__vpBlur = blur
      addEventListener('resize', blur)
    })
    await composer(page).click()
    await page.setViewportSize(PHONE_LANDSCAPE)
    await expect(composer(page)).not.toBeFocused()

    // WebKit delivers `resize` late: remove the defect before the second half, or
    // the rotation back blurs the composer this half focuses.
    await page.evaluate(() => removeEventListener('resize', (window as unknown as { __vpBlur: () => void }).__vpBlur))
    await page.setViewportSize(PHONE)
    await composer(page).focus()
    await page.evaluate(() => {
      const cover = document.createElement('div')
      cover.style.cssText = 'position:fixed;left:0;right:0;bottom:0;height:60%;background:#000;z-index:999'
      document.body.append(cover)
    })
    expect((await focusedPlacement(page))?.obscured).toBe(true)
  })

  test('J8: text outside every live region is reported as unannounced', async ({ page }) => {
    await openSeededRoute(page, ROUTES[1])
    await seed(page, '<p>Reconnecting… (seeded, silent)</p>')
    expect(await liveRegionOf(page.getByText('Reconnecting… (seeded, silent)'))).toBeNull()
  })

  test('the walk starts at the top of the page, not at an autofocused control', async ({ page }) => {
    await openSeededRoute(page, ROUTES[0])
    await newSessionPrompt(page).focus()
    await focusDocumentEdge(page)
    await page.keyboard.press('Tab')
    expect(await page.evaluate(() => document.activeElement?.closest('[data-region]')?.getAttribute('data-region'))).not.toBe('app.dock')
  })
})
