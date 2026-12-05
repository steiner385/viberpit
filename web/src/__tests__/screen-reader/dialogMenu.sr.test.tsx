/**
 * J7 + SC 2.1.2 / 2.4.3 / 4.1.2 — open and close a dialog and a menu, by ear (#1416).
 *
 * "Focus moves in, is trapped in the dialog, and returns to the trigger. Escape
 * closes." Driven by the reader's own key presses (`virtual.press`), so focus
 * moves exactly as the trap and the browser's default Tab handling move it.
 * Dialog: `ConfirmDialog` over the `Dialog` primitive. Menu: `EffortPicker`, a
 * shipped trigger + the `Menu` primitive.
 */
import { describe, it, expect, afterEach, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { useState } from 'react'
import { ConfirmDialog } from '@/ui/ConfirmDialog'
import { ExportMenu } from '@/features/sessions/ExportMenu'
import { EffortPicker } from '@/features/sessions/composer/EffortPicker'
vi.mock('@/api/transcript', () => ({ downloadTranscript: vi.fn() }))
import { heard, resetLog, settle, startReader, virtual } from './sr'

afterEach(async () => { await virtual.stop() })

async function press(key: string) {
  await virtual.press(key)
  await settle()
}

/** Tab to the first focusable control in the document and activate it. */
async function openFromKeyboard() {
  await press('Tab')
  await press('Enter')
}

function DeleteHook() {
  const [open, setOpen] = useState(false)
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>Delete hook…</button>
      <button type="button">Background action</button>
      <ConfirmDialog
        open={open}
        onClose={() => setOpen(false)}
        onConfirm={() => setOpen(false)}
        title="Delete hook?"
        description="It runs on every session."
        confirmLabel="Delete"
      />
    </>
  )
}

describe('J7 — dialog', () => {
  it('opening moves focus inside, and the dialog is spoken with its role and name first', async () => {
    render(<DeleteHook />)
    await startReader()
    await openFromKeyboard()
    const said = await heard()
    const dialog = said.indexOf('dialog, Delete hook?, It runs on every session., modal')
    expect(dialog).toBeGreaterThan(said.indexOf('button, Delete hook…'))
    expect(said[dialog + 1]).toBe('button, Cancel')
    expect(screen.getByRole('dialog')).toContainElement(document.activeElement as HTMLElement)
  })

  it('Tab and Shift+Tab cycle inside the dialog — never reaching the page behind it', async () => {
    render(<DeleteHook />)
    await startReader()
    await openFromKeyboard()
    await resetLog()
    for (let i = 0; i < 4; i++) await press('Tab')
    for (let i = 0; i < 4; i++) await press('Shift+Tab')
    const said = await heard()
    expect(new Set(said)).toEqual(new Set(['button, Cancel', 'button, Delete']))
  })

  it('Escape closes it, and focus — with the reader — returns to the trigger', async () => {
    render(<DeleteHook />)
    await startReader()
    await openFromKeyboard()
    await resetLog()
    await press('Escape')
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(await heard()).toEqual(['button, Delete hook…'])
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Delete hook…' }))
  })
})

function Effort() {
  const [effort, setEffort] = useState('medium')
  return <EffortPicker effort={effort} efforts={['low', 'medium', 'high']} onSelect={setEffort} />
}

describe('J7 — menu', () => {
  it('the trigger says it opens a menu; opening lands on a positioned item; arrows move through items', async () => {
    render(<Effort />)
    await startReader()
    await press('Tab')
    expect(await virtual.lastSpokenPhrase()).toBe('button, Effort: medium, not expanded, has popup menu')
    await press('Enter')
    expect(await virtual.lastSpokenPhrase()).toMatch(/^menuitem\w*, low, .*position 1, set size 3$/)
    await press('ArrowDown')
    expect(await virtual.lastSpokenPhrase()).toMatch(/^menuitem\w*, medium, .*position 2, set size 3$/)
  })

  it('Escape closes it and returns focus to the trigger, spoken collapsed again', async () => {
    render(<Effort />)
    await startReader()
    await press('Tab')
    await press('Enter')
    await resetLog()
    await press('Escape')
    expect(screen.queryByRole('menu')).toBeNull()
    expect(await heard()).toEqual(['button, Effort: medium, not expanded, has popup menu'])
  })
})

describe('J7 — hand-built menu (ExportMenu, #3670)', () => {
  it('opening lands on the first item, arrows move, Escape returns to the collapsed trigger', async () => {
    render(<ExportMenu sessionId="s" />)
    await startReader()
    await press('Tab')
    expect(await virtual.lastSpokenPhrase()).toMatch(/not expanded, has popup menu$/)
    await press('Enter')
    expect(await virtual.lastSpokenPhrase()).toMatch(/^menuitem, Markdown/)
    await press('ArrowDown')
    expect(await virtual.lastSpokenPhrase()).toMatch(/^menuitem, Raw JSONL/)
    await resetLog()
    await press('Escape')
    expect(screen.queryByRole('menu')).toBeNull()
    expect(await heard()).toEqual([expect.stringMatching(/^button, Export transcript, not expanded/)])
  })
})

describe('J7 — negative control: a hand-rolled overlay fails every one of these', () => {
  function Popup() {
    const [open, setOpen] = useState(false)
    return (
      <>
        <button type="button" onClick={() => setOpen(true)}>Delete hook…</button>
        <button type="button">Background action</button>
        {open && (
          <div className="fixed inset-0">
            <p>Delete hook?</p>
            <button type="button" onClick={() => setOpen(false)}>Cancel</button>
            <button type="button">Delete</button>
          </div>
        )}
      </>
    )
  }

  it('no dialog role or name is spoken, focus stays outside, Tab escapes, Escape does nothing', async () => {
    render(<Popup />)
    await startReader()
    await openFromKeyboard()
    expect((await heard()).some((p) => p.startsWith('dialog,'))).toBe(false)
    expect(await virtual.lastSpokenPhrase()).not.toBe('button, Cancel')
    await resetLog()
    for (let i = 0; i < 4; i++) await press('Tab')
    expect(await heard()).toContain('button, Background action')
    await press('Escape')
    expect(screen.getByText('Delete hook?')).toBeInTheDocument()
  })
})
