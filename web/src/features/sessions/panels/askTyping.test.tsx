/** Typing an answer must survive the card remounting, and must never answer the card. */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { Block } from '@/session/reducer'
import { PendingQuestionPanel } from './PendingQuestionPanel'
import { PermissionCard } from './PermissionCard'

const q = (id: string): Block => ({
  kind: 'question', id, questionId: id, header: id, question: '?',
  options: [{ label: `${id}-A` }, { label: `${id}-B` }], multiSelect: false, live: true,
})
const panel = (ids: string[], onAnswer = vi.fn()) => (
  <PendingQuestionPanel turns={[{ id: 't', role: 'assistant', blocks: ids.map(q) }]}
    onAnswer={onAnswer} onChat={vi.fn()} armedQuestionId={null} />
)
const plan: Extract<Block, { kind: 'permission' }> = {
  kind: 'permission', id: 'p1', permId: 'p1', tool: 'ExitPlanMode', toolKind: 'unknown',
  input: { plan: 'step' }, plan: true,
}

beforeEach(() => sessionStorage.clear())

describe('typing an answer', () => {
  it('focuses the box when "Write a response" opens', async () => {
    const user = userEvent.setup()
    render(panel(['q1']))
    await user.click(screen.getByRole('button', { name: /write a response/i }))
    expect(screen.getByLabelText('Write a response')).toHaveFocus()
  })

  it('resumes the text and focus after a remount, and Space types', async () => {
    const user = userEvent.setup()
    const onAnswer = vi.fn()
    const first = render(panel(['q1'], onAnswer))
    await user.click(screen.getByRole('button', { name: /write a response/i }))
    await user.keyboard('hello')
    first.unmount()
    render(panel(['q1'], onAnswer))
    await user.keyboard(' world')
    expect(screen.getByLabelText('Write a response')).toHaveValue('hello world')
    expect(onAnswer).not.toHaveBeenCalled()
  })

  it('forgets the draft once it is sent', async () => {
    const user = userEvent.setup()
    const first = render(panel(['q1']))
    await user.click(screen.getByRole('button', { name: /write a response/i }))
    await user.keyboard('done')
    await user.click(screen.getByRole('button', { name: 'Send response' }))
    first.unmount()
    render(panel(['q1']))
    expect(screen.queryByLabelText('Write a response')).toBeNull()
  })

  it('keeps staged answers and the current question of a group', async () => {
    const user = userEvent.setup()
    const first = render(panel(['q1', 'q2']))
    await user.click(screen.getByRole('radio', { name: 'q1-B' }))
    await user.click(screen.getByRole('button', { name: 'Next question' }))
    first.unmount()
    render(panel(['q1', 'q2']))
    expect(screen.getByRole('radio', { name: 'q1-B' })).toBeChecked()
    expect(screen.getByText(/Question 2 of 2/)).toBeInTheDocument()
  })

  it('resumes a plan comment instead of focusing Approve', async () => {
    const user = userEvent.setup()
    const onDecision = vi.fn()
    const first = render(<PermissionCard block={plan} onDecision={onDecision} />)
    await user.click(screen.getByRole('button', { name: /keep planning/i }))
    await user.keyboard('use')
    first.unmount()
    render(<PermissionCard block={plan} onDecision={onDecision} />)
    await user.keyboard(' tabs')
    expect(screen.getByLabelText('What should change?')).toHaveValue('use tabs')
    expect(onDecision).not.toHaveBeenCalled()
  })
})

describe('a card arriving while the user types elsewhere', () => {
  it('leaves focus in the message box', async () => {
    const user = userEvent.setup()
    const onAnswer = vi.fn()
    const ui = (ids: string[]) => <><textarea aria-label="Message" />{panel(ids, onAnswer)}</>
    const { rerender } = render(ui([]))
    await user.click(screen.getByLabelText('Message'))
    await user.keyboard('one')
    rerender(ui(['q1']))
    await user.keyboard(' two')
    expect(screen.getByLabelText('Message')).toHaveValue('one two')
    expect(onAnswer).not.toHaveBeenCalled()
  })

  it('still focuses the first option when the message box is empty', async () => {
    const user = userEvent.setup()
    const ui = (ids: string[]) => <><textarea aria-label="Message" />{panel(ids)}</>
    const { rerender } = render(ui([]))
    await user.click(screen.getByLabelText('Message'))
    rerender(ui(['q1']))
    expect(screen.getByRole('radio', { name: 'q1-A' })).toHaveFocus()
  })
})
