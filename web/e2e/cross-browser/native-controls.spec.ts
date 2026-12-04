/**
 * Native `<select>` gaps the broad nightly found on WebKit (#1412, G14).
 *
 * The representative routes in `shell-modes` / `wcag-adaptations` never put a
 * hand-rolled native select in the tab order, so two WebKit-only defects went
 * unseen there and showed up only when the nightly pointed WebKit at the whole
 * suite:
 *
 *   - WebKit neither computes nor paints a `box-shadow` on a native control, so
 *     the `focus-visible:ring-*` every hand-rolled select relies on drew nothing:
 *     a Safari keyboard user saw no focus on any of them (SC 2.4.7). Same cause
 *     as the checkbox/radio gap #1416 fixed; same rule in `index.css` now.
 *   - A select whose SELECTED value is long (an untrusted runner hostname) leaks
 *     its text into the ancestor's scrollable overflow, so the Move-to-host dialog
 *     scrolled sideways at every width (SC 1.4.10). Chromium and Firefox clip it.
 *     That regression is `move-session.spec.ts` in this directory.
 */
import { test, expect } from '@playwright/test'
import { walkFocus } from '../support/adaptations'
import { openSeededRoute } from '../support/routes'

test.use({ viewport: { width: 1280, height: 800 } })

test('Settings › Rules: a focused native select shows focus (SC 2.4.7)', async ({ page }) => {
  // Not one of the five top-level ROUTES: it is here for its hand-rolled selects
  // (`NotificationRulesSection`), which no top-level route puts in the tab order.
  await openSeededRoute(page, { path: '/settings/rules', name: 'Settings' })
  await expect(page.locator('select').first()).toBeVisible()
  const stops = await walkFocus(page)
  const selects = stops.filter((s) => s.what.startsWith('select '))
  // Not vacuous: the walk must actually have reached a select.
  expect(selects.length, 'the tab walk never reached a native select').toBeGreaterThan(0)
  expect(selects.filter((s) => !s.hasIndicator).map((s) => s.what), 'native selects with no visible focus indicator').toEqual([])
})
