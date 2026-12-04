// @vitest-environment node
import { readdirSync, readFileSync, statSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, it, expect } from 'vitest'

/**
 * WCAG 1.4.3 (#3665): `opacity-50/60/70` on a text element drops it below 4.5:1.
 * Dim text through `text-ink-muted` instead. The files below keep the utility
 * for a reason that is not dimmed text; any NEW use elsewhere fails this guard.
 */
const SRC_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const BARE = /(?<![:\w-])opacity-(?:50|60|70)\b/

const ALLOWED: Record<string, string> = {
  'features/sessions/WorkingIndicator.tsx': 'aria-hidden decorative spinner glyph',
  'features/sessions/transcript/SessionPlaceholder.tsx': 'aria-hidden decorative glyph',
  'features/sessions/files/FileSearch.tsx': 'stale results container (transient state)',
  'features/sessions/composer/FastToggle.tsx': 'degraded = disabled-style control',
  'features/sessions/panels/PendingPromptNote.tsx': 'aria-hidden shimmer spinner glyph',
  'features/sessions/list/PrPill.tsx': 'stage label on a state-coloured chip (text-current)',
  'features/sessions/list/SessionCard.tsx': 'pending placeholder card (inert)',
  'features/sessions/rail/DiscardWorktreeDialog.tsx': 'disabled checkbox label',
  'features/accounts/UsageBadge.tsx': 'non-text usage bar',
  'features/accounts/AccountsManager.tsx': 'disabled account row',
  'ui/RadioGroup.tsx': 'disabled option',
  'ui/Checkbox.tsx': 'disabled control',
  'ui/Menu.tsx': 'disabled item',
  'pipeline/StatusStrip.tsx': 'empty-bucket tile mirrors disabled button',
  'pipeline/HealthHeader.tsx': 'comment explaining the removed idiom',
}

function sourceFiles(dir: string): string[] {
  const out: string[] = []
  for (const name of readdirSync(dir)) {
    if (name === 'node_modules' || name === 'dist') continue
    const full = path.join(dir, name)
    if (statSync(full).isDirectory()) out.push(...sourceFiles(full))
    else if (/\.tsx$/.test(name) && !/\.test\.tsx$/.test(name)) out.push(full)
  }
  return out
}

describe('opacity-dimmed text', () => {
  it('the guard can fail: it matches a bare utility but not a variant', () => {
    expect('class="text-xs opacity-60"'.match(BARE)).toHaveLength(1)
    expect('disabled:opacity-50 hover:opacity-70'.match(BARE)).toBeNull()
  })

  it('no file outside the reviewed allowlist uses bare opacity-50/60/70', () => {
    const offenders = sourceFiles(SRC_ROOT)
      .map((f) => path.relative(SRC_ROOT, f))
      .filter((rel) => !(rel in ALLOWED))
      .filter((rel) => BARE.test(readFileSync(path.join(SRC_ROOT, rel), 'utf-8')))
    expect(offenders).toEqual([])
  })
})
