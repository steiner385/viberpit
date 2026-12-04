// @vitest-environment node
import { describe, it, expect } from 'vitest'
// Raw source, not the compiled sheet: we need the three authored theme blocks
// (`:root`, the prefers-color-scheme override, `:root[data-theme="dark"]`) with
// their literal `--t-*: #rrggbb` values. tokenBridge.test.ts imports the same
// file with `?inline` for the *compiled* utilities; this is the other half.
import css from '@/index.css?raw'
import listControlStyles from '@/ui/list/listControlStyles.ts?raw'

/*
 * Colour-contrast conformance for the design tokens (WCAG 2.x, AA).
 *
 * Why this file exists as pure arithmetic and not as an axe assertion: the axe
 * checks in the component tests run in jsdom, which applies no stylesheet, so
 * axe's `color-contrast` rule always reports `incomplete` — and
 * `toHaveNoViolations()` only inspects `violations`. Those assertions therefore
 * cannot fail on contrast, and did not when four token pairs were measurably
 * below 4.5:1. This test reads the tokens straight out of index.css and does
 * the maths, so a regression in a hex value is caught at the source.
 *
 * The text pairs render normal-size text (12px `font-medium` pills/banners), so
 * their AA threshold is 4.5:1 — not the 3:1 large-text allowance. The non-text
 * pairs (focus rings, control boundaries, state fills) are held at SC 1.4.11's
 * 3:1.
 */

const AA_NORMAL_TEXT = 4.5

type Tokens = Record<string, string>

/** Slice out the `{ … }` body that follows `selector`, honouring nesting. */
function blockBody(source: string, selector: string): string {
  const at = source.indexOf(selector)
  if (at === -1) throw new Error(`index.css: no block found for selector \`${selector}\``)
  let i = source.indexOf('{', at)
  if (i === -1) throw new Error(`index.css: selector \`${selector}\` has no body`)
  let depth = 0
  const start = i + 1
  for (; i < source.length; i++) {
    if (source[i] === '{') depth++
    else if (source[i] === '}' && --depth === 0) return source.slice(start, i)
  }
  throw new Error(`index.css: unterminated block for selector \`${selector}\``)
}

/** Every `--t-name: #rrggbb` declaration in a block, keyed without the `--t-` prefix. */
function parseTokens(body: string): Tokens {
  const out: Tokens = {}
  for (const m of body.matchAll(/--t-([a-z0-9-]+)\s*:\s*(#[0-9a-fA-F]{6})\b/g)) {
    out[m[1]] = m[2].toLowerCase()
  }
  return out
}

const LIGHT_SELECTOR = ':root {'
const DARK_MEDIA_SELECTOR = ':root:not([data-theme="light"]) {'
const DARK_ATTR_SELECTOR = ':root[data-theme="dark"] {'

const light = parseTokens(blockBody(css, LIGHT_SELECTOR))
const darkMedia = parseTokens(blockBody(css, DARK_MEDIA_SELECTOR))
const darkAttr = parseTokens(blockBody(css, DARK_ATTR_SELECTOR))

// The dark blocks omit `-strong` on purpose (it inherits from `:root` and is
// deliberately theme-invariant), so fall back to the light block for anything
// a dark block does not restate — that is what the cascade actually does.
const resolve = (base: Tokens, overrides: Tokens): Tokens => ({ ...base, ...overrides })

const BLOCKS: Array<{ name: string; tokens: Tokens }> = [
  { name: 'light', tokens: light },
  { name: 'dark (prefers-color-scheme)', tokens: resolve(light, darkMedia) },
  { name: 'dark ([data-theme="dark"])', tokens: resolve(light, darkAttr) },
]

/* ── WCAG 2.x relative luminance + contrast ratio ─────────────────────────── */

function channel(v: number): number {
  const c = v / 255
  return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4)
}

function luminance(hex: string): number {
  const n = parseInt(hex.slice(1), 16)
  const r = channel((n >> 16) & 0xff)
  const g = channel((n >> 8) & 0xff)
  const b = channel(n & 0xff)
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}

export function contrastRatio(fg: string, bg: string): number {
  const a = luminance(fg)
  const b = luminance(bg)
  const [hi, lo] = a > b ? [a, b] : [b, a]
  return (hi + 0.05) / (lo + 0.05)
}

/** Composite `fg` at `alpha` over `bg` — what `opacity-N` actually paints. */
export function composite(fg: string, bg: string, alpha: number): string {
  const f = parseInt(fg.slice(1), 16)
  const b = parseInt(bg.slice(1), 16)
  const mix = (shift: number) =>
    Math.round(((f >> shift) & 0xff) * alpha + ((b >> shift) & 0xff) * (1 - alpha))
  return '#' + [16, 8, 0].map((s) => mix(s).toString(16).padStart(2, '0')).join('')
}

/* ── The pairs the UI actually renders ────────────────────────────────────── */

/** Tone name → the token supplying its *text* colour. Neutral pills take their
 *  ink from `--t-ink-muted`, not from `--t-neutral`. */
const TONE_TEXT: Record<string, string> = {
  danger: 'danger',
  success: 'success',
  accent: 'accent',
  neutral: 'ink-muted',
  info: 'info',
  warning: 'warning',
}
const TONES = Object.keys(TONE_TEXT)

type Pair = { fg: string; bg: string }

const PAIRS: Pair[] = [
  // Pill / badge: each tone's text on its own wash.
  ...TONES.map((tone) => ({ fg: TONE_TEXT[tone], bg: `${tone}-wash` })),
  // Banner body copy is always `text-ink-muted`, on any of the six washes.
  ...TONES.map((tone) => ({ fg: 'ink-muted', bg: `${tone}-wash` })),
  // Plain body text on a surface.
  { fg: 'ink', bg: 'surface' },
  { fg: 'ink-muted', bg: 'surface' },
]

/* ── Non-text pairs (SC 1.4.11, 3:1) ──────────────────────────────────────── */

const NON_TEXT = 3

/** Every surface a control or its ring can sit on. */
const SURFACES = ['canvas', 'surface', 'surface-raised']

const SOURCES = import.meta.glob<string>(['/src/**/*.tsx', '!/src/**/*.test.tsx'], {
  query: '?raw', import: 'default', eager: true,
})
const source = (path: string): string => {
  const text = SOURCES[path]
  if (text === undefined) throw new Error(`contrast.test: ${path} not found`)
  return text
}
/** The one token in `classes` matching `pattern`'s capture group. */
const tokenIn = (classes: string, pattern: RegExp): string => {
  const m = classes.match(pattern)
  if (!m) throw new Error(`contrast.test: ${pattern} not found in ${classes.slice(0, 120)}`)
  return m[1]
}

/** Focus-ring colours actually written on a focus utility anywhere in the app. */
const FOCUS_RING_TOKENS = [...new Set(
  Object.values(SOURCES).flatMap((text) =>
    [...text.matchAll(/focus(?:-visible|-within)?:ring-([a-z]+(?:-[a-z]+)*)/g)].map((m) => m[1])),
)].filter((t) => t !== 'inset' && !t.startsWith('offset')).sort()

const BORDER_TOKEN = /(?:^|['\s])border-((?!\d)[a-z]+(?:-[a-z]+)*)/
/** `controlClass` (ui/Input — shared by Textarea and Select): its resting border. */
const CONTROL_BORDER = tokenIn(tokenIn(source('/src/ui/Input.tsx'), /export const controlClass =([\s\S]*?)\n\n/), BORDER_TOKEN)
/** `listControlClass` — every list column's search box and group/sort selects. */
const LIST_CONTROL_BORDER = tokenIn(tokenIn(listControlStyles, /export const listControlClass = cn\(([\s\S]*?)\n\)/), BORDER_TOKEN)
/** ui/Switch: the two track states and the thumb in each. */
const SWITCH = (() => {
  const text = source('/src/ui/Switch.tsx')
  const [on, off] = tokenIn(text, /checked \? ('[^']*' : '[^']*')/).split(' : ')
  const [thumbOn, thumbOff] = tokenIn(text, /checked \? ('translate[^']*' : '[^']*')/).split(' : ')
  return {
    onFill: tokenIn(on, /bg-([a-z-]+)/),
    offFill: tokenIn(off, /bg-([a-z-]+)/),
    offBorder: tokenIn(off, /border-([a-z-]+)/),
    thumbOn: tokenIn(thumbOn, /bg-([a-z-]+)/),
    thumbOff: tokenIn(thumbOff, /bg-([a-z-]+)/),
  }
})()
/** ui/Checkbox: a native box, so its checked fill is the `accent-color`. */
const CHECK_FILL = tokenIn(source('/src/ui/Checkbox.tsx'), /\baccent-([a-z-]+)/)

const NON_TEXT_PAIRS: Pair[] = [
  // A text field's border is its only identification (its fill is the surface).
  ...SURFACES.map((bg) => ({ fg: CONTROL_BORDER, bg })),
  ...SURFACES.map((bg) => ({ fg: LIST_CONTROL_BORDER, bg })),
  // aria-invalid swaps that border to danger.
  ...SURFACES.map((bg) => ({ fg: 'danger', bg })),
  // Switch off: the track outline is what shows where the thumb can travel.
  ...SURFACES.map((bg) => ({ fg: SWITCH.offBorder, bg })),
  { fg: SWITCH.thumbOff, bg: SWITCH.offFill },
  // Switch on, and a checked checkbox/radio: the fill IS the state.
  ...SURFACES.map((bg) => ({ fg: SWITCH.onFill, bg })),
  { fg: SWITCH.thumbOn, bg: SWITCH.onFill },
  ...SURFACES.map((bg) => ({ fg: CHECK_FILL, bg })),
]

function failingPairs(tokens: Tokens, pairs: Pair[], min: number): string[] {
  const failures: string[] = []
  for (const { fg, bg } of pairs) {
    const fgHex = tokens[fg]
    const bgHex = tokens[bg]
    if (!fgHex || !bgHex) {
      failures.push(`index.css defines no --t-${fgHex ? bg : fg}`)
      continue
    }
    const ratio = contrastRatio(fgHex, bgHex)
    if (ratio < min) failures.push(`--t-${fg} ${fgHex} against --t-${bg} ${bgHex} = ${ratio.toFixed(2)}, need >= ${min}`)
  }
  return failures
}

describe('design-token colour contrast (WCAG 2.x AA, normal text)', () => {
  it('parses all three theme blocks out of index.css', () => {
    expect(Object.keys(light).length).toBeGreaterThan(10)
    expect(Object.keys(darkMedia).length).toBeGreaterThan(10)
    expect(Object.keys(darkAttr).length).toBeGreaterThan(10)
  })

  for (const { name, tokens } of BLOCKS) {
    it(`${name}: every text/background pair clears ${AA_NORMAL_TEXT}:1`, () => {
      const failures: string[] = []
      for (const { fg, bg } of PAIRS) {
        const fgHex = tokens[fg]
        const bgHex = tokens[bg]
        expect(fgHex, `${name}: index.css defines no --t-${fg}`).toBeTruthy()
        expect(bgHex, `${name}: index.css defines no --t-${bg}`).toBeTruthy()
        const ratio = contrastRatio(fgHex, bgHex)
        if (ratio < AA_NORMAL_TEXT) {
          failures.push(
            `${name}: text-${fg} ${fgHex} on bg-${bg} ${bgHex} = ${ratio.toFixed(2)},` +
              ` need >= ${AA_NORMAL_TEXT}`,
          )
        }
      }
      expect(failures, failures.join('\n')).toEqual([])
    })
  }

  it('the two dark blocks declare identical values (a fix must land in both)', () => {
    const drift: string[] = []
    for (const key of new Set([...Object.keys(darkMedia), ...Object.keys(darkAttr)])) {
      if (darkMedia[key] !== darkAttr[key]) {
        drift.push(
          `--t-${key}: prefers-color-scheme block has ${darkMedia[key] ?? '(absent)'},` +
            ` [data-theme="dark"] block has ${darkAttr[key] ?? '(absent)'}`,
        )
      }
    }
    expect(drift, drift.join('\n')).toEqual([])
  })

  /* ── SC 1.4.11 Non-text Contrast (3:1) ───────────────────────────────────
   * The parts of a control a person needs to SEE to find it and read its state:
   * the focus ring, the boundary of a control whose boundary is its only
   * identification (text fields, an unchecked switch track), and the state
   * indicators (a switch's on-track and thumb, a checkbox/radio's checked fill).
   * The tokens are read out of the primitives' own class strings below, so
   * moving `controlClass` back to a decorative edge — or a new ring colour
   * appearing on a focus utility — changes what is measured here.
   * `e2e/cross-browser/wcag-non-text-contrast.spec.ts` measures the same thing
   * on the rendered page. */
  for (const { name, tokens } of BLOCKS) {
    it(`${name}: every focus-ring colour clears ${NON_TEXT}:1 on every surface it can sit on`, () => {
      expect(FOCUS_RING_TOKENS.length, 'no focus:ring-* utilities found in web/src').toBeGreaterThan(0)
      expect(failingPairs(tokens, FOCUS_RING_TOKENS.flatMap((fg) => SURFACES.map((bg) => ({ fg, bg }))), NON_TEXT)).toEqual([])
    })
    it(`${name}: control boundaries and state indicators clear ${NON_TEXT}:1`, () => {
      expect(failingPairs(tokens, NON_TEXT_PAIRS, NON_TEXT)).toEqual([])
    })
  }

  it('reads the boundary tokens from the primitives that paint them', () => {
    // Guards the derivation above: if a class string is reworded so the regex
    // no longer finds a token, fail here rather than measure nothing.
    expect(CONTROL_BORDER).toBe('edge-strong')
    expect(LIST_CONTROL_BORDER).toBe('edge-strong')
    expect(SWITCH.offBorder).toBe('edge-strong')
    expect(SWITCH.onFill).toBe('accent')
    expect(CHECK_FILL).toBe('accent')
  })

  it('the checker can fail: the decorative --t-edge is below 3:1 as a control boundary', () => {
    // `--t-edge` is a hairline divider (fine: decoration is exempt). It was the
    // text-field border until #1416 — 1.36:1 on white — which is what this catches.
    expect(failingPairs(light, [{ fg: 'edge', bg: 'surface' }], NON_TEXT)).toHaveLength(1)
  })

  // #1402: completed dependencies used `opacity-60` on top of muted ink,
  // which composites well below 4.5:1 and bypasses every token-pair check.
  // Strike-through now carries the "done" meaning on `text-ink-muted` instead.
  for (const { name, tokens } of BLOCKS) {
    it(`${name}: a completed dependency (line-through text-ink-muted) clears ${AA_NORMAL_TEXT}:1`, () => {
      expect(contrastRatio(tokens['ink-muted'], tokens['surface'])).toBeGreaterThanOrEqual(AA_NORMAL_TEXT)
    })
    it(`${name}: the retired opacity-60 treatment is measurably below ${AA_NORMAL_TEXT}:1`, () => {
      const faded = composite(tokens['ink-muted'], tokens['surface'], 0.6)
      expect(contrastRatio(faded, tokens['surface'])).toBeLessThan(AA_NORMAL_TEXT)
    })
  }
})
