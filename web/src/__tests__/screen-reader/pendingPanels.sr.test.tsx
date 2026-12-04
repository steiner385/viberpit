/**
 * J3 / J4 — answering a session, by ear (#1416).
 *
 * J3: "The permission request interrupts. The answer buttons are reachable and
 * named." J4: "The question and its options read in order." The two pinned
 * panels SessionBody renders above the composer are mounted empty, then given a
 * live block — the same transition a session makes when it stops to ask.
 */
import { describe, it, expect, afterEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import { PendingPermissionPanel } from '@/features/sessions/panels/PendingPermissionPanel'
import { PendingQuestionPanel } from '@/features/sessions/panels/PendingQuestionPanel'
import type { Turn } from '@/session/reducer'
import { heard, readThrough, resetLog, settle, startReader, virtual } from './sr'

afterEach(async () => { await virtual.stop() })

const noop = () => {}

const permissionTurn: Turn = {
  id: 't1', role: 'assistant',
  blocks: [{ kind: 'permission', id: 'p1', permId: 'p1', tool: 'Write', toolKind: 'write', input: { file_path: '/tmp/x.md' }, plan: false }],
}

const questionTurn: Turn = {
  id: 't1', role: 'assistant',
  blocks: [{
    kind: 'question', id: 'q1', questionId: 'q1', header: 'Branch', question: 'Which branch should I target?',
    options: [{ label: 'main' }, { label: 'release' }, { label: 'hotfix' }], multiSelect: false, live: true,
  }],
}

/** Read the named region from its start to its end, returning only that stretch. */
async function readRegion(name: string): Promise<string[]> {
  await resetLog()
  await virtual.perform(virtual.commands.moveToPreviousRegion)
  if (!(await virtual.lastSpokenPhrase()).startsWith(`region, ${name}`)) {
    await virtual.perform(virtual.commands.moveToNextRegion)
  }
  expect(await virtual.lastSpokenPhrase()).toBe(`region, ${name}`)
  await readThrough(`end of region, ${name}`)
  return heard()
}

describe('J3 — a permission request interrupts and its answers are named', () => {
  it('arriving, it takes focus, so its first answer is spoken at once', async () => {
    const { rerender } = render(<PendingPermissionPanel turns={[]} onDecision={noop} />)
    await startReader()
    rerender(<PendingPermissionPanel turns={[permissionTurn]} onDecision={noop} />)
    await settle()
    expect(await heard()).toContain('button, Allow once — Write: /tmp/x.md')
  })

  it('reads as a named group whose every answer button has a name naming the tool', async () => {
    render(<PendingPermissionPanel turns={[permissionTurn]} onDecision={noop} />)
    await settle()
    await startReader()
    const read = await readRegion('Pending permission')
    expect(read).toContain('group, Permission request: Write: /tmp/x.md')
    const buttons = read.filter((p) => p.startsWith('button, '))
    expect(buttons.map((b) => b.split(':')[0])).toEqual(['button, Allow once — Write', 'button, Allow for this session — Write', 'button, Deny — Write'])
    for (const b of buttons) expect(b).toContain('Write: /tmp/x.md')
    // WCAG 2.2 SC 2.5.3 Label in Name: each name starts with the visible label, so "click Allow once" lands.
    const visible = screen.getAllByRole('button').map((el) => el.textContent?.trim() ?? '')
    for (const label of ['Allow once', 'Allow for this session', 'Deny']) {
      expect(visible).toContain(label)
      expect(buttons.some((b) => b.startsWith(`button, ${label} — `))).toBe(true)
    }
  })
})

describe('J4 — the question and its options read in order', () => {
  it('region, then the header, the question, then each option with its position, then the escape hatches', async () => {
    render(<PendingQuestionPanel turns={[questionTurn]} onAnswer={noop} onChat={noop} armedQuestionId={null} />)
    await settle()
    await startReader()
    const read = await readRegion('Pending question')
    const at = (phrase: string | RegExp) => read.findIndex((p) => (typeof phrase === 'string' ? p === phrase : phrase.test(p)))
    const order = [
      at('group, Branch'),
      at('Which branch should I target?'),
      at('radiogroup, Branch'),
      at(/^radio, main, .*position 1, set size 3$/),
      at(/^radio, release, .*position 2, set size 3$/),
      at(/^radio, hotfix, .*position 3, set size 3$/),
      at('button, Write a response'),
      at('button, Chat about this'),
    ]
    expect(order.every((i) => i >= 0)).toBe(true)
    expect([...order].sort((a, b) => a - b)).toEqual(order)
  })

  it('arriving, it puts focus on the first option, so the reader lands in the question', async () => {
    const { rerender } = render(<PendingQuestionPanel turns={[]} onAnswer={noop} onChat={noop} armedQuestionId={null} />)
    await startReader()
    rerender(<PendingQuestionPanel turns={[questionTurn]} onAnswer={noop} onChat={noop} armedQuestionId={null} />)
    await settle()
    expect((await heard()).some((p) => /^radio, main, .*position 1, set size 3$/.test(p))).toBe(true)
  })

  it('the escape-hatch buttons are named by their words alone — decorative emoji are hidden', async () => {
    render(<PendingQuestionPanel turns={[questionTurn]} onAnswer={noop} onChat={noop} armedQuestionId={null} />)
    await settle()
    await startReader()
    const buttons = (await readRegion('Pending question')).filter((p) => p.startsWith('button, '))
    expect(buttons).toEqual(['button, Write a response', 'button, Chat about this'])
  })
})

describe('J3/J4 — negative controls: the same assertions fail on seeded markup', () => {
  it('icon-only answer buttons and div "options" give no names and no positions', async () => {
    render(
      <section aria-label="Pending question">
        <p>Which branch should I target?</p>
        <div><div>main</div><div>release</div><div>hotfix</div></div>
        <button type="button"><svg aria-hidden="true" /></button>
        <button type="button">✍️ Write a response</button>
      </section>,
    )
    await startReader()
    const read = await readRegion('Pending question')
    expect(read.some((p) => /^radio, main, .*position 1, set size 3$/.test(p))).toBe(false)
    const buttons = read.filter((p) => p === 'button' || p.startsWith('button, '))
    expect(buttons).toContain('button')
    expect(buttons).not.toEqual(['button, Write a response', 'button, Chat about this'])
  })
})
