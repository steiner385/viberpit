/**
 * #1416 — SC 1.4.11 Non-text Contrast on the rendered page, per top-level route,
 * in both themes.
 *
 *   - Focus indicator: at every tab stop, the colour focus adds (an outline, a
 *     ring, a border or a fill change) against the colour it is painted on.
 *   - Control boundary: every visible, enabled text field, select, checkbox,
 *     radio and switch is identifiable at 3:1 — by its border (or a wrapper's
 *     that hugs it), or, failing that, by a fill that stands out.
 *
 * `src/__tests__/contrast.test.ts` holds the same pairs at the token level; this
 * catches what token maths cannot — a one-off class, a translucent wash, a
 * colour the engine composites differently. What the user agent paints on its
 * own — an unchecked native checkbox, the `outline-style: auto` ring — is
 * measured and published but exempt (1.4.11's user-agent clause; see
 * `UA_EXEMPT`), because that rendering is the engine's theme, not ours: WebKit's
 * is visibly paler than Chromium's. Icons and graphics are not measured
 * here (the analyzer limitation is recorded in the conformance matrix).
 */
import { test, expect, type Page } from '@playwright/test'
import {
  belowNonTextMin, controlBoundaryContrast, focusIndicatorContrast, readFocusIndicator, UA_EXEMPT,
} from '../support/nonTextContrast'
import { openSeededRoute, ROUTES } from '../support/routes'
import { publishEvidence } from '../support/evidence'

const THEMES = ['light', 'dark'] as const

async function openInTheme(page: Page, route: (typeof ROUTES)[number], theme: (typeof THEMES)[number]) {
  await page.emulateMedia({ colorScheme: theme, reducedMotion: 'reduce' })
  await openSeededRoute(page, route)
  // Settings sections mount their fields after their own queries resolve; a
  // read before that measures an empty page and passes for the wrong reason.
  await page.waitForLoadState('networkidle')
  await page.evaluate((t) => { document.documentElement.dataset.theme = t }, theme)
}

const describe = (r: { what: string; ratio: number; detail?: string; indicator?: string; against?: string; kind?: string; via?: string }): string =>
  `${r.what}: ${r.kind ?? r.via} ${r.detail ?? `${r.indicator} on ${r.against}`} = ${r.ratio}`

test.describe('Non-text contrast (SC 1.4.11)', () => {
  test.use({ viewport: { width: 1280, height: 800 } })

  for (const theme of THEMES) {
    for (const route of ROUTES) {
      test(`${route.name} (${theme}): every focus indicator clears 3:1`, async ({ page }, testInfo) => {
        await openInTheme(page, route, theme)
        const stops = await focusIndicatorContrast(page)
        await publishEvidence(testInfo, `${route.name}-${theme}-focus-contrast.json`, JSON.stringify(stops, null, 2), 'application/json')
        expect(stops.length, 'no tab stops reached').toBeGreaterThan(0)
        expect(stops.filter((s) => s.kind === 'none').map((s) => s.what), 'tab stops with no focus indicator to measure').toEqual([])
        expect(belowNonTextMin(stops).map(describe), 'focus indicators under 3:1 against their background').toEqual([])
      })

      test(`${route.name} (${theme}): every form control boundary clears 3:1`, async ({ page }, testInfo) => {
        await openInTheme(page, route, theme)
        const controls = await controlBoundaryContrast(page)
        await publishEvidence(testInfo, `${route.name}-${theme}-control-contrast.json`, JSON.stringify(controls, null, 2), 'application/json')
        // Pipeline is a board with no form fields; every other route has some, so
        // an empty reading there means the page was read before it rendered.
        if (route.path !== '/pipeline') expect(controls.length, 'no form controls measured').toBeGreaterThan(0)
        expect(belowNonTextMin(controls).map(describe), 'form controls not identifiable at 3:1').toEqual([])
      })
    }
  }
})

test.describe('The non-text contrast checks can fail', () => {
  test.use({ viewport: { width: 1024, height: 768 } })

  const seed = (page: Page, html: string) => page.evaluate((markup) => {
    const scratch = document.createElement('div')
    scratch.style.cssText = 'position:fixed;top:8px;left:8px;padding:16px;background:#ffffff;z-index:2147483647'
    scratch.innerHTML = markup
    document.body.appendChild(scratch)
  }, html)

  test('a pale focus ring is reported, a strong one is not', async ({ page }) => {
    await openInTheme(page, ROUTES[0], 'light')
    await page.addStyleTag({ content: `
      #seed-pale:focus { outline: none; box-shadow: 0 0 0 2px oklch(0.93 0.01 250); }
      #seed-strong:focus { outline: none; box-shadow: 0 0 0 2px oklch(0.5 0.2 260); }
    ` })
    await seed(page, '<button id="seed-pale">Pale ring</button> <button id="seed-strong">Strong ring</button>')
    await page.locator('#seed-pale').focus()
    const pale = await readFocusIndicator(page)
    expect(pale?.kind).toBe('ring')
    expect(pale!.ratio).toBeLessThan(3)
    await page.locator('#seed-strong').focus()
    const strong = await readFocusIndicator(page)
    expect(strong?.kind).toBe('ring')
    expect(strong!.ratio).toBeGreaterThanOrEqual(3)
  })

  test('a pale outline in color() notation is reported', async ({ page }) => {
    await openInTheme(page, ROUTES[0], 'light')
    await page.addStyleTag({ content: '#seed-outline:focus { outline: 2px solid color(srgb 0.9 0.9 0.9); outline-offset: 2px; }' })
    await seed(page, '<button id="seed-outline">Pale outline</button>')
    await page.locator('#seed-outline').focus()
    const reading = await readFocusIndicator(page)
    expect(reading?.kind).toBe('outline')
    expect(reading!.ratio).toBeLessThan(3)
  })

  test('a UA focus ring is read from the pixels focus changed, not from a neighbour', async ({ page }) => {
    await openInTheme(page, ROUTES[0], 'dark')
    // A bare link takes the UA ring (`outline-style: auto`); the bold black text
    // beside it would read as 21:1 if the probe sampled the band unconditionally.
    await seed(page, '<a href="#seed" id="seed-ua">UA ring</a><b style="color:#000;font-size:40px">NEIGHBOUR</b>')
    await page.keyboard.press('Tab') // so the programmatic focus below is :focus-visible
    await page.locator('#seed-ua').focus()
    const reading = await readFocusIndicator(page)
    expect(reading?.kind).toBe('outline')
    expect(reading?.indicator).toContain('UA focus ring')
    expect(reading?.indicator).not.toContain('#000000')
    expect(reading!.ratio).toBeGreaterThan(1) // something focus painted was found and measured
    // How strongly the UA paints its own ring is the engine's business (Chromium
    // and Firefox ≥4.5:1, Playwright's WebKit 2.84:1): reported, never failed.
    expect(reading?.exempt).toBe(UA_EXEMPT.uaFocusRing)
    expect(belowNonTextMin([reading!])).toEqual([])
    expect(await page.evaluate(() => document.activeElement?.id)).toBe('seed-ua') // focus restored
  })

  test('a text field with a hairline border is reported unless a fill identifies it', async ({ page }) => {
    await openInTheme(page, ROUTES[0], 'light')
    await seed(page, [
      '<input aria-label="Seeded hairline" style="border:1px solid #d9dde3;background:#ffffff">',
      '<input aria-label="Seeded filled" style="border:1px solid #d9dde3;background:#646a77;color:#fff">',
    ].join(' '))
    const readings = await controlBoundaryContrast(page)
    const seeded = readings.filter((r) => r.what.includes('Seeded'))
    expect(seeded.map((r) => r.what)).toEqual(['input "Seeded hairline"', 'input "Seeded filled"'])
    // The border is the hairline's only identification: reported.
    expect(belowNonTextMin(seeded).map((r) => r.what)).toEqual(['input "Seeded hairline"'])
    // The same hairline on a field whose fill stands out: identified by the fill.
    expect(seeded[1].via).toBe('fill')
  })

  test('a native checkbox the author dims is reported; the UA\'s own unchecked box is exempt', async ({ page }) => {
    await openInTheme(page, ROUTES[0], 'light')
    await seed(page, [
      '<input type="checkbox" aria-label="Seeded ghost" style="width:20px;height:20px;opacity:0.12">',
      '<input type="checkbox" aria-label="Seeded plain" style="width:20px;height:20px">',
    ].join(' '))
    const readings = await controlBoundaryContrast(page)
    const ghost = readings.find((r) => r.what.includes('Seeded ghost'))
    const plain = readings.find((r) => r.what.includes('Seeded plain'))
    expect(ghost?.via).toBe('pixels')
    expect(ghost!.ratio).toBeLessThan(3)
    expect(ghost?.exempt).toBeUndefined() // the author's opacity, so 1.4.11 applies
    expect(belowNonTextMin(readings).map((r) => r.what)).toContain('input "Seeded ghost"')
    // Untouched, the box is the engine's (#cdcdcd in Playwright's WebKit, 1.59:1):
    // measured and published, exempt under the criterion's user-agent clause.
    expect(plain?.via).toBe('pixels')
    expect(plain!.ratio).toBeGreaterThan(1)
    expect(plain?.exempt).toBe(UA_EXEMPT.nativeUnchecked)
    expect(belowNonTextMin(readings).map((r) => r.what)).not.toContain('input "Seeded plain"')
  })
})
