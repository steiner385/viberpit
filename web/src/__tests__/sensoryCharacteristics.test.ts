// @vitest-environment node
import { describe, it, expect } from 'vitest'
import ts from 'typescript'

/*
 * WCAG 2.2 SC 1.3.3 Sensory Characteristics (#1416): an instruction must not
 * rely SOLELY on shape, colour, size, visual location, orientation or sound —
 * "press the round button", "the field on the right", "the green one", "when
 * you hear the chime". A person who cannot see the layout, or who has it
 * reflowed onto a phone, cannot follow it.
 *
 * Every user-facing string in the app source is scanned: JSX text, and string
 * and template literals (copy constants, `aria-label`, `title`, `placeholder`,
 * toast and banner text all arrive as one of those). Comments are not, because
 * the TypeScript parser drops them — so a design note that says "the pill on
 * the right" is not a finding.
 *
 * The patterns are deliberately instruction-shaped (a verb or a control noun
 * next to the sensory word) rather than every "left" or "below": "below" in "two
 * or more below the limit" is arithmetic, not a direction. A hit that is not a
 * sensory-only instruction goes in ALLOWED with the reason; it is not silenced
 * by loosening a pattern.
 */

const SOURCES = import.meta.glob<string>(['/src/**/*.tsx', '!/src/**/*.test.tsx', '!/src/**/__tests__/**'], {
  query: '?raw', import: 'default', eager: true,
})

const COLOUR = '(?:green|red|blue|yellow|orange|amber|grey|gray|purple|pink)'
const CONTROL = '(?:button|link|icon|dot|badge|pill|tab|toggle|switch|field|box|menu|panel|option|arrow|circle|light|one)'

/** Instruction-shaped sensory references. Each names the characteristic it leans on. */
const SENSORY_PATTERNS: ReadonlyArray<{ kind: string; re: RegExp }> = [
  // "on the right", "in the top-left corner", "to the left of"
  { kind: 'location', re: /\b(?:on|to|in|at) the (?:far )?(?:left|right|top|bottom)(?:[- ](?:left|right|hand|side|corner|edge))*\b/i },
  { kind: 'location', re: /\b(?:left|right)[- ]hand (?:side|column|panel|pane)\b/i },
  // "the button below", "use the form above", "see below", "click above"
  { kind: 'location', re: new RegExp(`\\b${CONTROL}s? (?:below|above)\\b`, 'i') },
  { kind: 'location', re: /\b(?:see|click|tap|press|select|choose|use|follow|fill in|enter) (?:\w+ ){0,2}(?:below|above)\b/i },
  // "the green button", "the red one"
  { kind: 'colour', re: new RegExp(`\\bthe ${COLOUR} ${CONTROL}s?\\b`, 'i') },
  { kind: 'colour', re: new RegExp(`\\b(?:anything|everything|items?|rows?|text) (?:in|marked) ${COLOUR}\\b`, 'i') },
  // "the round button", "the square icon"
  { kind: 'shape', re: new RegExp(`\\b(?:round|circular|square|triangular|star-shaped) ${CONTROL}s?\\b`, 'i') },
  // "when you hear", "after the beep"
  { kind: 'sound', re: /\b(?:when|once|after|until) you hear\b|\b(?:after|at) the (?:beep|chime|tone|sound)\b/i },
]

/**
 * Hits reviewed and kept. Key: `<path>` + the exact matched text. Each entry
 * says why the string is not a sensory-only instruction.
 */
// The Understanding document for 1.3.3 accepts "above"/"below" when it means
// "before"/"after" in the reading order — a screen reader meets the referent in
// the same direction. Each "above"/"below" entry was checked to be exactly that.
const ALLOWED: Record<string, string> = {
  '/src/features/accounts/DeviceCodePanel.tsx link below':
    'The verification link is the next element in the DOM after this sentence and the code, and its text is the URL itself.',
  '/src/features/delivery/automation/ConfigInput.tsx Select repositories above':
    'Shown in place of a per-repo field; the repositories field precedes it in the same form, and is named "Repositories".',
  '/src/features/roadmap/detail/AutomationPolicyCard.tsx choose a level above':
    'The note renders after the Jobs fieldset in DOM order, and the dial it points to is labelled "Keep work moving", the name the note itself uses.',
  '/src/features/sessions/transcript/SessionPlaceholder.tsx see the error above':
    'The error banner is rendered before the placeholder in SessionBody (DOM order), and is a live region.',
  '/src/features/settings/sections/HooksSection.tsx one below':
    'The add-hook form follows this empty-state line in the DOM, under its own heading.',
  '/src/pipeline/LegendPanel.tsx at the top':
    'A legend describing the visual encoding, not an instruction; the rollup pill it describes carries its own text label.',
}

function sensoryHits(text: string): Array<{ kind: string; match: string }> {
  const out: Array<{ kind: string; match: string }> = []
  for (const { kind, re } of SENSORY_PATTERNS) {
    const m = text.match(re)
    if (m) out.push({ kind, match: m[0] })
  }
  return out
}

/** Every user-facing string in a .tsx source: JSX text plus string/template literals. */
function userFacingStrings(path: string, source: string): string[] {
  const file = ts.createSourceFile(path, source, ts.ScriptTarget.Latest, false, ts.ScriptKind.TSX)
  const out: string[] = []
  const visit = (node: ts.Node) => {
    if (ts.isImportDeclaration(node) || ts.isExportDeclaration(node)) return // module specifiers
    if (ts.isJsxAttribute(node) && node.name.getText(file) === 'className') return
    if (ts.isJsxText(node)) {
      const text = node.text.replace(/\s+/g, ' ').trim()
      if (text) out.push(text)
    } else if (ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node)) {
      out.push(node.text)
    } else if (ts.isTemplateExpression(node)) {
      // The literal parts, joined with a placeholder where each value goes.
      out.push([node.head.text, ...node.templateSpans.map((s) => s.literal.text)].join('…'))
    }
    ts.forEachChild(node, visit)
  }
  visit(file)
  // JSX splits copy around inline elements (`Choose <strong>Always allow…</strong> on`);
  // the element's whole text is what a reader gets, so scan it joined as well.
  file.forEachChild(function joinJsx(node: ts.Node): void {
    if (ts.isJsxElement(node)) {
      const joined = node.children.map((c) => (ts.isJsxText(c) ? c.text : ts.isJsxElement(c)
        ? c.children.filter(ts.isJsxText).map((t) => t.text).join(' ') : ' ')).join(' ').replace(/\s+/g, ' ').trim()
      if (joined) out.push(joined)
    }
    ts.forEachChild(node, joinJsx)
  })
  return out
}

describe('SC 1.3.3 Sensory Characteristics — instructions do not rely on shape, colour, location or sound', () => {
  it('scans the app source', () => {
    expect(Object.keys(SOURCES).length).toBeGreaterThan(200)
  })

  it('no user-facing string is a sensory-only instruction', () => {
    const findings = new Set<string>()
    const allowedSeen = new Set<string>()
    for (const [path, source] of Object.entries(SOURCES)) {
      for (const text of userFacingStrings(path, source)) {
        for (const hit of sensoryHits(text)) {
          const key = `${path} ${hit.match}`
          if (key in ALLOWED) { allowedSeen.add(key); continue }
          findings.add(`${path}: [${hit.kind}] "${hit.match}" in "${text.slice(0, 120)}"`)
        }
      }
    }
    expect([...findings], 'reword so the instruction names the control (its label), not where/what colour/what shape it is').toEqual([])
    // A stale allowance is a pattern that no longer needs one: drop it.
    expect(Object.keys(ALLOWED).filter((k) => !allowedSeen.has(k)), 'ALLOWED entries that match nothing').toEqual([])
  })

  describe('the scan can fail', () => {
    const seeded = `
      export function Seeded() {
        const help = 'Press the round button to start.'
        return (
          <div title="Click the green button when ready" aria-label={\`Use the menu on the right to \${'go'}\`}>
            Your changes are saved when you hear the chime.
            Fill in the <strong>form</strong> below and press Save.
            <p className="right-0 top-1/2">Two runs below the limit</p>
          </div>
        )
      }`
    const found = userFacingStrings('/src/Seeded.tsx', seeded).flatMap(sensoryHits)

    it.each([
      ['shape', 'round button'],
      ['colour', 'the green button'],
      ['location', 'on the right'],
      ['sound', 'when you hear'],
      ['location', 'fill in the form below'],
    ])('catches a seeded %s instruction ("%s")', (kind, match) => {
      expect(found.filter((f) => f.kind === kind).map((f) => f.match.toLowerCase())).toContain(match)
    })

    it('does not flag class names, arithmetic "below", or comments', () => {
      // `right-0 top-1/2` is a className; "two runs below the limit" names no control.
      expect(found.map((f) => f.match).filter((m) => /right-0|runs below/.test(m))).toEqual([])
      expect(userFacingStrings('/src/C.tsx', '// press the round button\nexport const x = 1').flatMap(sensoryHits)).toEqual([])
    })
  })
})
