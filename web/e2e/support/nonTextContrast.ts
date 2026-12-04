/**
 * SC 1.4.11 Non-text Contrast, measured on the rendered page (#1416).
 *
 * `src/__tests__/contrast.test.ts` does the token arithmetic; this measures what
 * the engine actually paints: the focus indicator at every tab stop, and the
 * boundary of every visible form control, each against the colour behind it.
 *
 * Every colour is read through a 1×1 canvas in the page, so whatever notation
 * the engine serialises a computed colour in (`rgb()`, `oklch()`, `color(srgb …)`)
 * comes back as the sRGB pixel the engine would paint. Native checkboxes and
 * radios are drawn by the UA, not by CSS, so for those the screenshot's own
 * pixels are read back through the same canvas.
 *
 * The 3:1 floor is the criterion's. `wcag-non-text-contrast.spec.ts` seeds a
 * low-contrast ring and border to prove each check can fail.
 */
import type { Page } from '@playwright/test'
import { NO_TRANSITIONS_CSS } from './adaptations'

export const NON_TEXT_MIN = 3

export interface IndicatorReading {
  /** Tag plus accessible-ish name, for the failure message. */
  what: string
  /** What the focus changed: a ring/outline colour, a border colour or a fill. */
  kind: 'outline' | 'ring' | 'border' | 'fill' | 'none'
  /** The indicator's sRGB colour and the colour it is measured against. */
  indicator: string
  against: string
  ratio: number
  /** Set when SC 1.4.11's user-agent clause exempts the reading (still measured, for the evidence). */
  exempt?: string
}

export interface BoundaryReading {
  what: string
  /** How the control is identified: its own border, a wrapper's border, its fill, or UA pixels. */
  via: 'border' | 'wrapper-border' | 'fill' | 'pixels' | 'none'
  ratio: number
  detail: string
  /** Set when SC 1.4.11's user-agent clause exempts the reading (still measured, for the evidence). */
  exempt?: string
}

/**
 * SC 1.4.11 does not apply where "the appearance of the component is determined
 * by the user agent and not modified by the author". Two things here are that,
 * and their rendering really does differ by engine — Playwright's WebKit build
 * paints its own (Adwaita) theme: an unchecked native checkbox/radio with a
 * #cdcdcd edge (1.59:1 on white) and an `outline-style: auto` ring in a pale
 * blue (2.84:1), where Chromium and Firefox paint ≥4.5:1. They are still
 * measured and published; they just cannot fail the gate.
 */
export const UA_EXEMPT = {
  nativeUnchecked: 'unchecked native checkbox/radio, painted by the user agent and not restyled by the author (1.4.11 UA exception)',
  uaFocusRing: 'the user agent\'s own focus ring (`outline-style: auto`), not modified by the author (1.4.11 UA exception)',
} as const

/* ── In-page probe ─────────────────────────────────────────────────────────
 * One self-contained function: Playwright serialises it with `toString()`, so
 * every helper it uses must be declared inside it. */

type ProbeRequest =
  | { op: 'focused' }
  | { op: 'boundaries'; selector: string }
  | { op: 'pixels'; png: string; bg: number[]; baseline?: string }

interface Box { x: number; y: number; width: number; height: number }

function probe(req: ProbeRequest): unknown {
  type RGBA = [number, number, number, number]
  const canvas = document.createElement('canvas')
  canvas.width = canvas.height = 1
  const ctx = canvas.getContext('2d', { willReadFrequently: true })!
  /** Any CSS colour → the sRGB pixel the engine paints for it. */
  const rgba = (css: string): RGBA => {
    ctx.clearRect(0, 0, 1, 1)
    ctx.fillStyle = 'rgba(0, 0, 0, 0)'
    ctx.fillStyle = css
    ctx.fillRect(0, 0, 1, 1)
    const d = ctx.getImageData(0, 0, 1, 1).data
    return [d[0], d[1], d[2], d[3] / 255]
  }
  const over = (top: RGBA, under: RGBA): RGBA => {
    const a = top[3]
    return [0, 1, 2].map((i) => top[i] * a + under[i] * (1 - a)).concat(1) as RGBA
  }
  const lum = (c: RGBA): number => {
    const ch = (v: number) => { const s = v / 255; return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4 }
    return 0.2126 * ch(c[0]) + 0.7152 * ch(c[1]) + 0.0722 * ch(c[2])
  }
  const ratio = (a: RGBA, b: RGBA): number => {
    const [x, y] = [lum(a), lum(b)]
    return Math.round(((Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05)) * 100) / 100
  }
  const hex = (c: RGBA) => '#' + c.slice(0, 3).map((v) => Math.round(v).toString(16).padStart(2, '0')).join('')
  /** The colour painted behind `from` (itself included): composite translucent fills up to the first opaque one. */
  const backgroundOf = (from: Element | null): RGBA => {
    const layers: RGBA[] = []
    for (let el = from; el; el = el.parentElement) {
      const c = rgba(getComputedStyle(el).backgroundColor)
      if (c[3] > 0) layers.push(c)
      if (c[3] >= 0.999) break
    }
    let out: RGBA = layers.length && layers[layers.length - 1][3] >= 0.999 ? layers.pop()! : [255, 255, 255, 1]
    for (let i = layers.length - 1; i >= 0; i--) out = over(layers[i], out)
    return out
  }
  const describe = (el: Element) => {
    const label = (el as HTMLInputElement).labels?.[0]?.textContent
    const name = (el.getAttribute('aria-label') ?? label ?? el.getAttribute('placeholder') ?? el.textContent ?? '').trim().slice(0, 40)
    return `${el.tagName.toLowerCase()} "${name}"`
  }
  /** Split a computed `box-shadow` into its shadows: colour, inset, and whether it paints anything. */
  const shadows = (value: string) => {
    if (!value || value === 'none') return []
    const parts: string[] = []
    let depth = 0, start = 0
    for (let i = 0; i < value.length; i++) {
      if (value[i] === '(') depth++
      else if (value[i] === ')') depth--
      else if (value[i] === ',' && depth === 0) { parts.push(value.slice(start, i)); start = i + 1 }
    }
    parts.push(value.slice(start))
    return parts.map((raw) => {
      const p = raw.trim()
      const colour = p.match(/^(?:[a-z-]+\([^)]*\)|#[0-9a-f]+|[a-z]+)/i)?.[0] ?? 'currentcolor'
      const lengths = p.slice(colour.length).match(/-?[\d.]+px/g)?.map(parseFloat) ?? []
      const c = rgba(colour)
      return { key: p, colour: c, inset: /\binset\b/.test(p), paints: c[3] > 0 && lengths.some((n) => n !== 0) }
    })
  }
  const borderPaints = (s: CSSStyleDeclaration) =>
    s.borderTopStyle !== 'none' && s.borderTopStyle !== 'hidden' && parseFloat(s.borderTopWidth) > 0

  if (req.op === 'focused') {
    const el = document.activeElement
    if (!(el instanceof HTMLElement) || el === document.body) return null
    const read = () => {
      const s = getComputedStyle(el)
      return {
        outline: s.outlineStyle !== 'none' && parseFloat(s.outlineWidth) > 0 ? s.outlineColor : null,
        outlineOffset: parseFloat(s.outlineOffset) || 0,
        // A stretched-link control draws its ring on `::after` (`ui/StatTiles`).
        shadows: [s.boxShadow, getComputedStyle(el, '::before').boxShadow, getComputedStyle(el, '::after').boxShadow].flatMap(shadows),
        border: borderPaints(s) ? s.borderTopColor : null,
        fill: rgba(s.backgroundColor),
      }
    }
    const focused = read()
    // Same element, minus focus — the approach `walkFocus` takes.
    el.blur()
    const blurred = read()
    el.focus({ preventScroll: true })
    const box = el.getBoundingClientRect()
    const base = {
      id: `${el.tagName}|${describe(el)}|${Math.round(box.left)},${Math.round(box.top)}`,
      what: describe(el),
    }
    const outside = backgroundOf(el.parentElement)
    const inside = backgroundOf(el)
    if (getComputedStyle(el).outlineStyle === 'auto') {
      // The UA's own ring (an element with no focus style of its own). Its
      // computed colour is one tone of what is painted — Chromium draws two —
      // so the caller reads the painted band from a screenshot instead.
      el.dataset.nonTextProbe = ''
      return { ...base, kind: 'outline', auto: true, bg: outside, box: { x: box.x, y: box.y, width: box.width, height: box.height } }
    }
    if (focused.outline && focused.outline !== blurred.outline) {
      const against = focused.outlineOffset < 0 ? inside : outside
      const c = over(rgba(focused.outline), against)
      return { ...base, kind: 'outline', indicator: hex(c), against: hex(against), ratio: ratio(c, against) }
    }
    const before = new Set(blurred.shadows.map((s) => s.key))
    const ring = focused.shadows.filter((s) => s.paints && !before.has(s.key))
    if (ring.length) {
      // The ring is the LAST painting shadow added (Tailwind lists the offset
      // shadow before the ring, and an earlier shadow paints on top of a later one).
      const r = ring[ring.length - 1]
      const against = r.inset ? inside : outside
      const c = over(r.colour, against)
      return { ...base, kind: 'ring', indicator: hex(c), against: hex(against), ratio: ratio(c, against) }
    }
    if (focused.border && focused.border !== blurred.border) {
      const c = over(rgba(focused.border), outside)
      return { ...base, kind: 'border', indicator: hex(c), against: hex(outside), ratio: ratio(c, outside) }
    }
    const was = over(blurred.fill, outside)
    const now = over(focused.fill, outside)
    if (hex(was) !== hex(now)) return { ...base, kind: 'fill', indicator: hex(now), against: hex(was), ratio: ratio(now, was) }
    return { ...base, kind: 'none', indicator: '', against: '', ratio: 0 }
  }

  if (req.op === 'boundaries') {
    const out: Array<Record<string, unknown>> = []
    let index = 0
    for (const el of document.querySelectorAll<HTMLElement>(req.selector)) {
      const i = index++
      if ((el as HTMLInputElement).disabled || el.getAttribute('aria-disabled') === 'true') continue // inactive: exempt
      const box = el.getBoundingClientRect()
      if (box.width < 6 || box.height < 6) continue // visually hidden (a custom control's real input)
      if (!el.checkVisibility({ opacityProperty: true, visibilityProperty: true })) continue
      const s = getComputedStyle(el)
      const outside = backgroundOf(el.parentElement)
      const base = { index: i, what: describe(el) }
      const native = el instanceof HTMLInputElement && (el.type === 'checkbox' || el.type === 'radio') && s.appearance !== 'none'
      if (native) {
        // Checked, the fill is the author's `accent-color`. Unchecked, the box is
        // the UA's — unless the author dimmed it (opacity/filter on it or above it).
        let opacity = 1
        let filtered = false
        for (let a: Element | null = el; a; a = a.parentElement) {
          const as = getComputedStyle(a)
          opacity *= parseFloat(as.opacity)
          if (as.filter !== 'none') filtered = true
        }
        const uaDefault = !(el as HTMLInputElement).checked && opacity >= 0.999 && !filtered
        out.push({ ...base, native: true, bg: outside, uaDefault })
        continue
      }
      const results: Array<{ via: string; ratio: number; detail: string }> = []
      if (borderPaints(s)) {
        const c = over(rgba(s.borderTopColor), outside)
        results.push({ via: 'border', ratio: ratio(c, outside), detail: `border ${hex(c)} on ${hex(outside)}` })
      } else {
        // A borderless field inside a box that draws the boundary for it (an
        // input group). Only a wrapper hugging the field counts.
        for (let p = el.parentElement, depth = 0; p && depth < 3; p = p.parentElement, depth++) {
          const ps = getComputedStyle(p)
          const pb = p.getBoundingClientRect()
          if (pb.height > box.height + 32 || pb.width > box.width + 160) break
          if (borderPaints(ps)) {
            const behind = backgroundOf(p.parentElement)
            const c = over(rgba(ps.borderTopColor), behind)
            results.push({ via: 'wrapper-border', ratio: ratio(c, behind), detail: `wrapper border ${hex(c)} on ${hex(behind)}` })
            break
          }
        }
      }
      // Otherwise identified: a fill that stands out from what is around it.
      const fill = backgroundOf(el)
      results.push({ via: 'fill', ratio: ratio(fill, outside), detail: `fill ${hex(fill)} on ${hex(outside)}` })
      const best = results.reduce((a, b) => (b.ratio > a.ratio ? b : a))
      out.push({ ...base, native: false, via: best.via, ratio: best.ratio, detail: results.map((r) => `${r.detail} = ${r.ratio}`).join('; ') })
    }
    return out
  }

  // op === 'pixels': the highest contrast of any screenshot pixel against `bg`
  // — only among the pixels that differ from `baseline`, when one is given.
  return (async () => {
    const decode = async (png: string) => {
      const img = new Image()
      img.src = `data:image/png;base64,${png}`
      await img.decode()
      const c = document.createElement('canvas')
      c.width = img.naturalWidth
      c.height = img.naturalHeight
      const x = c.getContext('2d', { willReadFrequently: true })!
      x.drawImage(img, 0, 0)
      return x.getImageData(0, 0, c.width, c.height).data
    }
    const d = await decode(req.png)
    const base = req.baseline ? await decode(req.baseline) : null
    const bg = req.bg as RGBA
    let best = 0
    let bestHex = ''
    for (let i = 0; i < d.length; i += 4) {
      if (base && base.length === d.length && Math.abs(d[i] - base[i]) + Math.abs(d[i + 1] - base[i + 1]) + Math.abs(d[i + 2] - base[i + 2]) < 6) continue
      const px: RGBA = [d[i], d[i + 1], d[i + 2], 1]
      const r = ratio(px, bg)
      if (r > best) { best = r; bestHex = hex(px) }
    }
    return { ratio: best, detail: bestHex ? `strongest pixel ${bestHex} on ${hex(bg)} = ${best}` : 'no pixel changed' }
  })()
}

/* ── Node-side API ───────────────────────────────────────────────────────── */

/** The focus indicator of whatever is focused now, or null if nothing is. */
export async function readFocusIndicator(page: Page): Promise<(IndicatorReading & { id: string }) | null> {
  const r = (await page.evaluate(probe, { op: 'focused' })) as
    (IndicatorReading & { id: string; auto?: boolean; bg?: number[]; box?: Box }) | null
  if (!r?.auto) return r
  // The control plus a band around it, focused and then not: only the pixels
  // focus changed are the indicator, so neither the control's own text nor a
  // neighbour can pass for one.
  const pad = 4
  const clip = { x: Math.max(0, r.box!.x - pad), y: Math.max(0, r.box!.y - pad), width: r.box!.width + 2 * pad, height: r.box!.height + 2 * pad }
  const shoot = async () => (await page.screenshot({ clip, animations: 'disabled' })).toString('base64')
  const png = await shoot()
  await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur())
  const baseline = await shoot()
  await page.evaluate(() => {
    // Re-focus what was focused; `focus()` after a key press keeps `:focus-visible`.
    const el = document.querySelector<HTMLElement>('[data-non-text-probe]')
    el?.focus({ preventScroll: true })
    el?.removeAttribute('data-non-text-probe')
  })
  const px = (await page.evaluate(probe, { op: 'pixels', png, bg: r.bg!, baseline })) as { ratio: number; detail: string }
  return {
    id: r.id, what: r.what, kind: 'outline', indicator: `UA focus ring: ${px.detail}`, against: '', ratio: px.ratio,
    exempt: UA_EXEMPT.uaFocusRing,
  }
}

/**
 * Tab through the page from the top (the `walkFocus` walk) and read the focus
 * indicator's contrast at every stop. Ends when focus returns to a control
 * already seen, or after `max` stops.
 */
export async function focusIndicatorContrast(page: Page, max = 80): Promise<IndicatorReading[]> {
  await page.addStyleTag({ content: NO_TRANSITIONS_CSS })
  const seen = new Set<string>()
  const out: IndicatorReading[] = []
  for (let i = 0; i < max; i++) {
    await page.keyboard.press('Tab')
    const reading = await readFocusIndicator(page)
    if (!reading) continue
    if (seen.has(reading.id)) break
    seen.add(reading.id)
    out.push(reading)
  }
  return out
}

/** Text fields, selects, native and custom checkboxes/radios/switches. */
export const FORM_CONTROLS = [
  'input:not([type="hidden"]):not([type="button"]):not([type="submit"]):not([type="reset"])'
    + ':not([type="image"]):not([type="range"]):not([type="color"]):not([type="file"])',
  'textarea', 'select', '[role="switch"]', '[role="checkbox"]', '[role="radio"]',
].join(', ')

/**
 * The boundary contrast of every visible, enabled form control under `scope`:
 * its border (or the border of a wrapper hugging it) against the colour behind
 * it, or — if it is otherwise identified — its fill against that colour. The
 * best of those is the control's reading.
 */
export async function controlBoundaryContrast(page: Page): Promise<BoundaryReading[]> {
  type Raw = { index: number; what: string; native: boolean; uaDefault?: boolean; via?: BoundaryReading['via']; ratio?: number; detail?: string;
    bg?: number[] }
  const raw = (await page.evaluate(probe, { op: 'boundaries', selector: FORM_CONTROLS })) as Raw[]
  const out: BoundaryReading[] = []
  for (const r of raw) {
    if (!r.native) {
      out.push({ what: r.what, via: r.via ?? 'none', ratio: r.ratio ?? 0, detail: r.detail ?? '' })
      continue
    }
    // The locator scrolls a control below the fold of its pane into view first.
    const png = (await page.locator(FORM_CONTROLS).nth(r.index).screenshot({ animations: 'disabled' })).toString('base64')
    const px = (await page.evaluate(probe, { op: 'pixels', png, bg: r.bg! })) as { ratio: number; detail: string }
    out.push({ what: r.what, via: 'pixels', ratio: px.ratio, detail: px.detail, ...(r.uaDefault ? { exempt: UA_EXEMPT.nativeUnchecked } : {}) })
  }
  return out
}

/** Readings under 3:1 that the criterion applies to (UA-exempt ones are reported, not failed). */
export const belowNonTextMin = <T extends { ratio: number; exempt?: string }>(readings: T[]): T[] =>
  readings.filter((r) => r.ratio < NON_TEXT_MIN && !r.exempt)
