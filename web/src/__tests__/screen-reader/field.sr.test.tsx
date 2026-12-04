/**
 * J6 + SC 3.3.1 / 4.1.3 — a validation error, by ear (#1416).
 *
 * "The error is announced and tied to its field." `Field` renders the error as
 * `role="alert"` and appends its id to the control's `aria-describedby`. The
 * harness is a one-field form with a real validate-on-save flow.
 *
 * Model gap, stated rather than papered over: the virtual reader announces
 * mutations INSIDE an existing live region; it does not model the browser/AT
 * behaviour of announcing a role=alert node at the moment it is inserted. So
 * the FIRST appearance of an error is proven here as "an alert node appears in
 * the tree" (what AT keys that announcement on), and a CHANGED error — a
 * mutation inside the now-present alert — is proven as actually spoken. That
 * first-insertion announcement remains a manual §3 check (J6).
 */
import { describe, it, expect, afterEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState } from 'react'
import { Field } from '@/ui/Field'
import { Input } from '@/ui/Input'
import { Button } from '@/ui/Button'
import { announcements, heard, readThrough, resetLog, settle, startReader, virtual } from './sr'

afterEach(async () => { await virtual.stop() })

function validate(raw: string): string | undefined {
  const n = Number(raw)
  if (!Number.isInteger(n)) return 'Enter a whole number.'
  if (n < 1) return 'Must be at least 1.'
  if (n > 20) return 'Must be at most 20.'
  return undefined
}

function MaxSessionsForm() {
  const [value, setValue] = useState('0')
  const [error, setError] = useState<string | undefined>()
  return (
    <form aria-label="Session limits" onSubmit={(e) => { e.preventDefault(); setError(validate(value)) }}>
      <Field label="Max sessions" htmlFor="max" help="Between 1 and 20." error={error}>
        <Input id="max" value={value} invalid={!!error} onChange={(e) => setValue(e.target.value)} />
      </Field>
      <Button type="submit">Save</Button>
    </form>
  )
}

async function focusField() {
  await resetLog()
  screen.getByRole('textbox', { name: 'Max sessions' }).focus()
  await settle()
  return virtual.lastSpokenPhrase()
}

describe('J6 — the validation error is announced and tied to its field', () => {
  it('saving an invalid value puts an alert in the tree, read right after the field', async () => {
    const user = userEvent.setup()
    render(<MaxSessionsForm />)
    await startReader()
    await user.click(screen.getByRole('button', { name: 'Save' }))
    await settle()
    await resetLog()
    await virtual.perform(virtual.commands.moveToNextForm)
    await readThrough('end of form')
    const read = await heard()
    const field = read.findIndex((p) => p.startsWith('textbox, Max sessions'))
    const alert = read.indexOf('alert')
    expect(field).toBeGreaterThanOrEqual(0)
    expect(alert).toBeGreaterThan(field)
    expect(read[alert + 1]).toBe('Must be at least 1.')
  })

  it('focusing the field speaks the error as its description, and the field as invalid', async () => {
    const user = userEvent.setup()
    render(<MaxSessionsForm />)
    await startReader()
    await user.click(screen.getByRole('button', { name: 'Save' }))
    expect(await focusField()).toBe('textbox, Max sessions, 0, Between 1 and 20. Must be at least 1., invalid')
  })

  it('a changed error is spoken assertively, once', async () => {
    const user = userEvent.setup()
    render(<MaxSessionsForm />)
    await startReader()
    await user.click(screen.getByRole('button', { name: 'Save' }))
    await settle()
    const input = screen.getByRole('textbox', { name: 'Max sessions' })
    await user.clear(input)
    await user.type(input, '99')
    await user.click(screen.getByRole('button', { name: 'Save' }))
    await settle()
    expect((await announcements()).filter((a) => a.includes('Must be at most 20.'))).toEqual(['assertive: Must be at most 20.'])
  })

  it('fixing the value clears the error from the field description and the invalid state', async () => {
    const user = userEvent.setup()
    render(<MaxSessionsForm />)
    await startReader()
    await user.click(screen.getByRole('button', { name: 'Save' }))
    const input = screen.getByRole('textbox', { name: 'Max sessions' })
    await user.clear(input)
    await user.type(input, '5')
    await user.click(screen.getByRole('button', { name: 'Save' }))
    expect(await focusField()).toBe('textbox, Max sessions, 5, Between 1 and 20.')
  })
})

describe('J6 — negative control: an unwired error is neither tied nor announced', () => {
  function UnwiredForm({ error }: { error?: string }) {
    return (
      <form aria-label="Session limits">
        <label htmlFor="max">Max sessions</label>
        <input id="max" defaultValue="0" />
        <p className="text-danger">{error}</p>
      </form>
    )
  }

  it('focus speaks no error, and a changed error is never spoken', async () => {
    const { rerender } = render(<UnwiredForm error="Must be at least 1." />)
    await startReader()
    expect(await focusField()).not.toContain('Must be at least 1.')
    expect(await virtual.lastSpokenPhrase()).not.toContain('invalid')
    rerender(<UnwiredForm error="Must be at most 20." />)
    await settle()
    expect(await announcements()).toEqual([])
  })
})
