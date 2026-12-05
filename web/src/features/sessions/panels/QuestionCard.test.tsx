import { describe, it, expect, beforeEach, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QuestionCard } from './QuestionCard'
import type { Block } from '@/session/reducer'

type QuestionBlock = Extract<Block, { kind: 'question' }>

const singleQ: QuestionBlock = {
  kind: 'question',
  id: 'q-1',
  questionId: 'q-1',
  header: 'Choose an option',
  question: 'Which would you prefer?',
  options: [{ label: 'Option A' }, { label: 'Option B' }],
  multiSelect: false,
}

describe('QuestionCard answered in the Claude app', () => {
  it('notes where it was answered and highlights the answer read back', () => {
    render(<QuestionCard block={{ ...singleQ, live: false, answered: ['Option B'], answeredVia: 'claude_app' }} onAnswer={() => {}} readOnly />)
    expect(screen.getByTestId('answered-in-claude-app')).toHaveTextContent('Answered in the Claude app')
    expect(screen.getByText('Option B').closest('li')).toHaveAttribute('aria-checked', 'true')
  })

  it('shows no note for an answer given in ViberPit', () => {
    render(<QuestionCard block={{ ...singleQ, live: false, answered: ['Option A'] }} onAnswer={() => {}} readOnly />)
    expect(screen.queryByTestId('answered-in-claude-app')).toBeNull()
  })
})

const multiQ: QuestionBlock = {
  ...singleQ,
  id: 'q-2',
  questionId: 'q-2',
  header: 'Choose multiple',
  question: 'Pick all that apply',
  multiSelect: true,
}

const describedQ: QuestionBlock = {
  ...singleQ,
  id: 'q-desc',
  questionId: 'q-desc',
  options: [
    { label: 'Option A', description: 'The first choice' },
    { label: 'Option B' },
  ],
}

describe('QuestionCard', () => {
  beforeEach(() => { vi.clearAllMocks() })

  it('renders header and question', () => {
    render(<QuestionCard block={singleQ} onAnswer={vi.fn()} />)
    expect(screen.getByText('Choose an option')).toBeInTheDocument()
    expect(screen.getByText('Which would you prefer?')).toBeInTheDocument()
  })

  it('renders options', () => {
    render(<QuestionCard block={singleQ} onAnswer={vi.fn()} />)
    expect(screen.getByText('Option A')).toBeInTheDocument()
    expect(screen.getByText('Option B')).toBeInTheDocument()
  })

  it('single-select auto-submits when an option is clicked', async () => {
    const user = userEvent.setup()
    const onAnswer = vi.fn()
    render(<QuestionCard block={singleQ} onAnswer={onAnswer} />)
    await user.click(screen.getByRole('radio', { name: 'Option A' }))
    expect(onAnswer).toHaveBeenCalledWith('q-1', ['Option A'])
  })

  it('single-select uses radiogroup role', () => {
    render(<QuestionCard block={singleQ} onAnswer={vi.fn()} />)
    expect(screen.getByRole('radiogroup')).toBeInTheDocument()
  })

  it('multi-select renders checkboxes', () => {
    render(<QuestionCard block={multiQ} onAnswer={vi.fn()} />)
    const checkboxes = screen.getAllByRole('checkbox')
    expect(checkboxes).toHaveLength(2)
  })

  it('multi-select submits selected items on Submit click', async () => {
    const user = userEvent.setup()
    const onAnswer = vi.fn()
    render(<QuestionCard block={multiQ} onAnswer={onAnswer} />)
    await user.click(screen.getByRole('checkbox', { name: /option a/i }))
    await user.click(screen.getByRole('button', { name: /submit/i }))
    expect(onAnswer).toHaveBeenCalledWith('q-2', ['Option A'])
  })

  it('multi-select collects multiple selections', async () => {
    const user = userEvent.setup()
    const onAnswer = vi.fn()
    render(<QuestionCard block={multiQ} onAnswer={onAnswer} />)
    await user.click(screen.getByRole('checkbox', { name: /option a/i }))
    await user.click(screen.getByRole('checkbox', { name: /option b/i }))
    await user.click(screen.getByRole('button', { name: /submit/i }))
    expect(onAnswer).toHaveBeenCalledWith('q-2', expect.arrayContaining(['Option A', 'Option B']))
  })

  it('renders both escape hatches for single-select', () => {
    render(<QuestionCard block={singleQ} onAnswer={vi.fn()} onChat={vi.fn()} />)
    expect(screen.getByRole('button', { name: /write a response/i })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /chat about this/i })).toBeInTheDocument()
  })

  it('renders both escape hatches for multi-select', () => {
    render(<QuestionCard block={multiQ} onAnswer={vi.fn()} onChat={vi.fn()} />)
    expect(screen.getByRole('button', { name: /write a response/i })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /chat about this/i })).toBeInTheDocument()
  })

  it('free-form: typing and sending calls onAnswer with mode "freeform"', async () => {
    const user = userEvent.setup()
    const onAnswer = vi.fn()
    render(<QuestionCard block={singleQ} onAnswer={onAnswer} onChat={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: /write a response/i }))
    await user.type(screen.getByRole('textbox', { name: /write a response/i }), 'my own answer')
    await user.click(screen.getByRole('button', { name: /send response/i }))
    expect(onAnswer).toHaveBeenCalledWith('q-1', ['my own answer'], 'freeform')
  })

  it('free-form: empty input does not submit', async () => {
    const user = userEvent.setup()
    const onAnswer = vi.fn()
    render(<QuestionCard block={singleQ} onAnswer={onAnswer} onChat={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: /write a response/i }))
    await user.click(screen.getByRole('button', { name: /send response/i }))
    expect(onAnswer).not.toHaveBeenCalled()
  })

  it('chat: clicking "Chat about this" calls onChat', async () => {
    const user = userEvent.setup()
    const onChat = vi.fn()
    render(<QuestionCard block={singleQ} onAnswer={vi.fn()} onChat={onChat} />)
    await user.click(screen.getByRole('button', { name: /chat about this/i }))
    expect(onChat).toHaveBeenCalledWith('q-1')
  })

  it('armedForChat: options collapse to a banner and Cancel calls onChat', async () => {
    const user = userEvent.setup()
    const onChat = vi.fn()
    render(<QuestionCard block={singleQ} onAnswer={vi.fn()} onChat={onChat} armedForChat />)
    expect(screen.queryByRole('radio', { name: 'Option A' })).not.toBeInTheDocument()
    expect(screen.getByText(/replying in chat/i)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /cancel/i }))
    expect(onChat).toHaveBeenCalledWith('q-1')
  })

  it('single-select: digit 2 answers with the second option', async () => {
    const user = userEvent.setup()
    const onAnswer = vi.fn()
    render(<QuestionCard block={singleQ} onAnswer={onAnswer} />)
    await user.keyboard('2')
    expect(onAnswer).toHaveBeenCalledWith('q-1', ['Option B'])
  })

  it('single-select: ArrowDown then Enter answers the highlighted option', async () => {
    const user = userEvent.setup()
    const onAnswer = vi.fn()
    render(<QuestionCard block={singleQ} onAnswer={onAnswer} />)
    await user.keyboard('{ArrowDown}{Enter}')
    expect(onAnswer).toHaveBeenCalledWith('q-1', ['Option B'])
  })

  it('single-select: first option is focused on mount', () => {
    render(<QuestionCard block={singleQ} onAnswer={vi.fn()} />)
    expect(screen.getByRole('radio', { name: 'Option A' })).toHaveFocus()
  })

  it('multi-select: digit toggles aria-checked', async () => {
    const user = userEvent.setup()
    render(<QuestionCard block={multiQ} onAnswer={vi.fn()} />)
    const optA = screen.getByRole('checkbox', { name: /option a/i })
    expect(optA).toHaveAttribute('aria-checked', 'false')
    await user.keyboard('1')
    expect(optA).toHaveAttribute('aria-checked', 'true')
  })

  it('multi-select: digit-toggle then Enter submits the checked set', async () => {
    const user = userEvent.setup()
    const onAnswer = vi.fn()
    render(<QuestionCard block={multiQ} onAnswer={onAnswer} />)
    await user.keyboard('1')        // toggle Option A
    await user.keyboard('{Enter}')  // submit
    expect(onAnswer).toHaveBeenCalledWith('q-2', ['Option A'])
  })

  it('multi-select: Space toggles the highlighted option', async () => {
    const user = userEvent.setup()
    const onAnswer = vi.fn()
    render(<QuestionCard block={multiQ} onAnswer={onAnswer} />)
    await user.keyboard(' ')        // toggle highlighted (Option A)
    await user.keyboard('{Enter}')
    expect(onAnswer).toHaveBeenCalledWith('q-2', ['Option A'])
  })

  it('multi-select: typing a digit into the freeform textarea does not toggle', async () => {
    const user = userEvent.setup()
    render(<QuestionCard block={multiQ} onAnswer={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: /write a response/i }))
    const textarea = screen.getByRole('textbox', { name: /write a response/i })
    await user.type(textarea, '2')
    expect(textarea).toHaveValue('2')
    expect(screen.getByRole('checkbox', { name: /option b/i })).toHaveAttribute('aria-checked', 'false')
  })

  it('renders an option description when present', () => {
    render(<QuestionCard block={describedQ} onAnswer={vi.fn()} />)
    expect(screen.getByText('The first choice')).toBeInTheDocument()
  })

  it('renders no description element for options without one', () => {
    render(<QuestionCard block={describedQ} onAnswer={vi.fn()} />)
    // Option B has no description; only one description string exists.
    expect(screen.queryAllByText(/choice/i)).toHaveLength(1)
  })

  it('renders descriptions in read-only mode', () => {
    render(<QuestionCard block={describedQ} onAnswer={vi.fn()} readOnly />)
    expect(screen.getByText('The first choice')).toBeInTheDocument()
  })
})

describe('QuestionCard single-select checked state', () => {
  it('reports no option checked until one is chosen, wherever keyboard focus is', () => {
    render(<QuestionCard block={singleQ} onAnswer={vi.fn()} />)
    for (const name of ['Option A', 'Option B']) {
      expect(screen.getByRole('radio', { name })).toHaveAttribute('aria-checked', 'false')
    }
  })
})

describe('QuestionCard grouped (staged) single-select', () => {
  it('staging an option calls onStage instead of onAnswer', async () => {
    const user = userEvent.setup()
    const onAnswer = vi.fn()
    const onStage = vi.fn()
    render(<QuestionCard block={singleQ} onAnswer={onAnswer} onStage={onStage} staged={null} />)
    await user.click(screen.getByRole('radio', { name: 'Option A' }))
    expect(onStage).toHaveBeenCalledWith('q-1', { selected: ['Option A'], mode: 'option' })
    expect(onAnswer).not.toHaveBeenCalled()
  })

  it('reflects the staged option as checked', () => {
    render(
      <QuestionCard
        block={singleQ}
        onAnswer={vi.fn()}
        onStage={vi.fn()}
        staged={{ selected: ['Option B'], mode: 'option' }}
      />)
    expect(screen.getByRole('radio', { name: 'Option B' })).toHaveAttribute('aria-checked', 'true')
    expect(screen.getByRole('radio', { name: 'Option A' })).toHaveAttribute('aria-checked', 'false')
  })

  it('hides the chat hatch in grouped mode but keeps write-a-response', () => {
    render(<QuestionCard block={singleQ} onAnswer={vi.fn()} onStage={vi.fn()} onChat={vi.fn()} staged={null} />)
    expect(screen.queryByRole('button', { name: /chat about this/i })).toBeNull()
    expect(screen.getByRole('button', { name: /write a response/i })).toBeInTheDocument()
  })

  it('grouped freeform stages text instead of sending', async () => {
    const user = userEvent.setup()
    const onStage = vi.fn()
    render(<QuestionCard block={singleQ} onAnswer={vi.fn()} onStage={onStage} staged={null} />)
    await user.click(screen.getByRole('button', { name: /write a response/i }))
    await user.type(screen.getByRole('textbox', { name: /write a response/i }), 'custom text')
    await user.click(screen.getByRole('button', { name: /set response/i }))
    expect(onStage).toHaveBeenCalledWith('q-1', { selected: ['custom text'], mode: 'freeform' })
  })
})

describe('QuestionCard grouped (staged) multi-select', () => {
  it('toggling stages the next checked set and shows no per-card submit', async () => {
    const user = userEvent.setup()
    const onStage = vi.fn()
    render(<QuestionCard block={multiQ} onAnswer={vi.fn()} onStage={onStage} staged={{ selected: [], mode: 'option' }} />)
    expect(screen.queryByRole('button', { name: /^submit$/i })).toBeNull()
    await user.click(screen.getByRole('checkbox', { name: /option a/i }))
    expect(onStage).toHaveBeenCalledWith('q-2', { selected: ['Option A'], mode: 'option' })
  })

  it('reflects the staged checked set', () => {
    render(<QuestionCard block={multiQ} onAnswer={vi.fn()} onStage={vi.fn()} staged={{ selected: ['Option B'], mode: 'option' }} />)
    expect(screen.getByRole('checkbox', { name: /option b/i })).toHaveAttribute('aria-checked', 'true')
    expect(screen.getByRole('checkbox', { name: /option a/i })).toHaveAttribute('aria-checked', 'false')
  })

  it('unchecks a staged option on toggle', async () => {
    const user = userEvent.setup()
    const onStage = vi.fn()
    render(<QuestionCard block={multiQ} onAnswer={vi.fn()} onStage={onStage} staged={{ selected: ['Option A'], mode: 'option' }} />)
    await user.click(screen.getByRole('checkbox', { name: /option a/i }))
    expect(onStage).toHaveBeenCalledWith('q-2', { selected: [], mode: 'option' })
  })
})

describe('QuestionCard readOnly', () => {
  it('renders options inertly and never calls onAnswer when readOnly', async () => {
    const user = userEvent.setup()
    const onAnswer = vi.fn()
    render(<QuestionCard block={singleQ} onAnswer={onAnswer} readOnly />)
    expect(screen.getByText('Choose an option')).toBeInTheDocument()
    expect(screen.getByText('Which would you prefer?')).toBeInTheDocument()
    expect(screen.getByText('Option A')).toBeInTheDocument()
    // No interactive option buttons (read-only): clicking the text does nothing.
    await user.click(screen.getByText('Option A'))
    expect(onAnswer).not.toHaveBeenCalled()
    // No write/chat escape hatches in read-only mode.
    expect(screen.queryByText(/Write a response/)).toBeNull()
    expect(screen.queryByText(/Chat about this/)).toBeNull()
  })

  it('interactive mode still answers on option click', async () => {
    const user = userEvent.setup()
    const onAnswer = vi.fn()
    render(<QuestionCard block={singleQ} onAnswer={onAnswer} />)
    await user.click(screen.getByRole('radio', { name: 'Option A' }))
    expect(onAnswer).toHaveBeenCalledWith('q-1', ['Option A'])
  })

  it('answered (read-only) marks the chosen option checked and leaves others unchecked', () => {
    render(<QuestionCard block={{ ...singleQ, answered: ['Option B'] }} onAnswer={vi.fn()} readOnly />)
    const chosen = screen.getByRole('radio', { name: /Option B/ })
    const other = screen.getByRole('radio', { name: /Option A/ })
    expect(chosen).toHaveAttribute('aria-checked', 'true')
    expect(other).not.toHaveAttribute('aria-checked', 'true')
  })

  it('answered (read-only) surfaces a free-form reply that is not one of the options', () => {
    render(<QuestionCard block={{ ...singleQ, answered: ['something custom'] }} onAnswer={vi.fn()} readOnly />)
    expect(screen.getByText(/Your answer:/)).toBeInTheDocument()
    expect(screen.getByText(/something custom/)).toBeInTheDocument()
  })
})
