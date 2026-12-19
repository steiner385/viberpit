import { useEffect, useRef } from 'react'
import { CheckSquare, Square, Check } from 'lucide-react'
import type { Block } from '@/session/reducer'
import { cn } from '@/lib/utils'
import { useCardKeyboard } from '@/features/sessions/useCardKeyboard'
import { focusWouldInterruptTyping } from '@/lib/isTypingTarget'
import { questionDraftId, useAskDraft } from './askDraft'

type QuestionBlock = Extract<Block, { kind: 'question' }>

type AnswerMode = 'option' | 'freeform' | 'chat'

export type StagedAnswer = { selected: string[]; mode: Exclude<AnswerMode, 'chat'> }

interface Props {
  block: QuestionBlock
  onAnswer: (questionId: string, selected: string[], mode?: AnswerMode) => void
  onChat?: (questionId: string) => void
  armedForChat?: boolean
  readOnly?: boolean
  staged?: StagedAnswer | null
  onStage?: (questionId: string, answer: StagedAnswer) => void
  /**
   * Auto-focus the first option on mount. Defaults to true for a standalone
   * card; QuestionGroup sets it false for off-screen carousel cards so they
   * don't scroll the shared track to themselves and hijack the view.
   */
  autoFocusOptions?: boolean
}

/** A card's unfinished answer (see `askDraft`): the reply box and the multi-select ticks. */
const EMPTY_DRAFT = { writing: false, text: '', checked: [] as string[] }

function optionLabel(opt: Record<string, unknown>): string {
  return String(opt.label ?? opt)
}

function optionDescription(opt: Record<string, unknown>): string | null {
  const d = opt.description
  return typeof d === 'string' && d.trim() ? d : null
}

const hatchBtn = cn(
  'rounded px-3 py-2 text-xs font-medium min-h-target',
  'bg-surface border border-edge',
  'text-ink hover:bg-accent-wash',
  'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent',
)

function MultiSelectOptions({
  block, checked, onToggle, onSubmit, showSubmit, autoFocus,
}: {
  block: QuestionBlock
  checked: Set<string>
  onToggle: (label: string) => void
  onSubmit?: () => void
  showSubmit: boolean
  autoFocus: boolean
}) {
  const kb = useCardKeyboard({
    count: block.options.length,
    multiSelect: true,
    autoFocus,
    onToggle: (i) => onToggle(optionLabel(block.options[i])),
    onSubmit: () => onSubmit?.(),
  })
  return (
    <>
      <div className="space-y-1 mb-3" {...kb.containerProps}>
        {block.options.map((opt, i) => {
          const label = optionLabel(opt)
          const isChecked = checked.has(label)
          return (
            <button
              key={i}
              type="button"
              role="checkbox"
              aria-checked={isChecked}
              {...kb.itemProps(i)}
              onClick={() => onToggle(label)}
              className={cn(
                'flex items-start gap-2 w-full text-left rounded px-3 py-2 text-sm',
                'bg-surface border border-edge',
                'text-ink',
                'hover:bg-accent-wash',
                isChecked && 'ring-2 ring-accent bg-accent-wash',
                'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent',
                'min-h-target',
              )}
            >
              <span aria-hidden="true" className="inline-flex w-4 items-center justify-center">
                {isChecked ? <CheckSquare size={14} /> : <Square size={14} />}
              </span>
              <span className="block">
                <span className="block">{label}</span>
                {optionDescription(opt) && (
                  <span className="block text-xs text-ink-muted mt-0.5">
                    {optionDescription(opt)}
                  </span>
                )}
              </span>
            </button>
          )
        })}
      </div>
      {showSubmit && (
        <button
          type="button"
          onClick={() => onSubmit?.()}
          className={cn(
            'rounded px-4 py-2 text-sm font-medium',
            'bg-accent text-accent-ink hover:bg-accent/90',
            'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent',
            'min-h-target',
          )}
        >
          Submit
        </button>
      )}
    </>
  )
}

function SingleSelectOptions({
  block, onPick, selectedLabel, autoFocus,
}: { block: QuestionBlock; onPick: (label: string) => void; selectedLabel?: string; autoFocus: boolean }) {
  const headerId = `q-header-${block.questionId}`
  const kb = useCardKeyboard({
    count: block.options.length,
    autoFocus,
    onActivate: (i) => onPick(optionLabel(block.options[i])),
  })
  return (
    <div role="radiogroup" aria-labelledby={headerId} className="space-y-1" {...kb.containerProps}>
      {block.options.map((opt, i) => {
        const label = optionLabel(opt)
        // Checked only once an option is actually chosen. It used to follow the
        // roving keyboard focus (`kb.activeIndex`), so a screen reader announced
        // the focused option as "checked" before the user had picked anything
        // (SC 4.1.2); focus is conveyed by the ring, not by the checked state.
        const checked = selectedLabel !== undefined && label === selectedLabel
        return (
          <button
            key={i}
            type="button"
            role="radio"
            aria-checked={checked}
            {...kb.itemProps(i)}
            onClick={() => onPick(label)}
            className={cn(
              'w-full text-left rounded px-3 py-2 text-sm',
              'bg-surface border border-edge',
              'text-ink',
              'hover:bg-accent-wash',
              checked && 'ring-2 ring-accent bg-accent-wash',
              'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent',
              'min-h-target',
            )}
          >
            <span className="block">{label}</span>
            {optionDescription(opt) && (
              <span className="block text-xs text-ink-muted mt-0.5">
                {optionDescription(opt)}
              </span>
            )}
          </button>
        )
      })}
    </div>
  )
}

export function QuestionCard({ block, onAnswer, onChat, armedForChat = false, readOnly = false, staged, onStage, autoFocusOptions = true }: Props) {
  // Kept across remounts, so a re-render of the panel never wipes a half-typed reply.
  const [saved, updateSaved, forgetSaved] = useAskDraft(questionDraftId(block.questionId), EMPTY_DRAFT)
  const { writing, text: draft } = saved
  const localChecked = new Set(saved.checked)
  const replyRef = useRef<HTMLTextAreaElement>(null)

  // The reply box takes focus when it opens — and again on a remount that resumes it,
  // caret at the end, so typing carries on where it stopped. Only on the visible card
  // (`autoFocusOptions`), and never from someone typing elsewhere.
  useEffect(() => {
    const el = replyRef.current
    if (!writing || !autoFocusOptions || !el || el === document.activeElement) return
    if (focusWouldInterruptTyping(el)) return
    el.focus({ preventScroll: true })
    el.setSelectionRange(el.value.length, el.value.length)
  }, [writing, autoFocusOptions])

  /** Send an answer (standalone card) and drop its saved draft. */
  const answer = (selected: string[], mode?: AnswerMode) => {
    forgetSaved()
    // No trailing `mode` for a plain pick: callers assert the exact two-arg call.
    if (mode) onAnswer(block.questionId, selected, mode)
    else onAnswer(block.questionId, selected)
  }

  const grouped = typeof onStage === 'function'

  const containerClass = 'rounded border border-edge p-3 my-1'
  const headerId = `q-header-${block.questionId}`

  const heading = (
    <>
      <div id={headerId} className="mb-1 text-sm font-medium text-ink">
        {block.header}
      </div>
      <p className="mb-3 text-sm text-ink">{block.question}</p>
    </>
  )

  const orphanedNotice = block.orphaned && !readOnly && (
    <div
      data-testid="orphaned-question-notice"
      className="mb-2 rounded border border-warning bg-warning-wash/70 px-2 py-1.5 text-xs text-warning"
    >
      A daemon restart interrupted this question, so the original turn is gone.
      Your choice will be sent as a new message and the session will continue from
      there.
    </div>
  )

  // Read-only — historical/replayed, OR resolved in place once answered. When the
  // user has answered, `block.answered` carries the chosen labels: highlight those
  // options so the card reads as "here's what you picked", anchored where it was asked.
  if (readOnly) {
    const answered = block.answered ?? []
    const picked = new Set(answered)
    // Free-form / chat replies aren't among the offered options — surface them verbatim.
    const optionLabels = new Set(block.options.map((o) => optionLabel(o)))
    const freeform = answered.filter((a) => !optionLabels.has(a))
    return (
      <div role="group" aria-labelledby={headerId} className={containerClass}>
        {heading}
        <ul className="space-y-1">
          {block.options.map((opt) => {
            const label = optionLabel(opt)
            const isPicked = picked.has(label)
            return (
              <li
                key={label}
                aria-checked={isPicked || undefined}
                role={picked.size > 0 ? 'radio' : undefined}
                className={cn(
                  'flex items-start gap-2 rounded px-3 py-2 text-sm border',
                  isPicked
                    ? 'border-accent bg-accent-wash text-ink ring-1 ring-accent'
                    : 'border-edge bg-canvas text-ink-muted',
                )}
              >
                {picked.size > 0 && (
                  <span aria-hidden="true" className="inline-flex w-4 items-center justify-center">
                    {isPicked ? <Check size={14} /> : null}
                  </span>
                )}
                <span className="block">
                  <span className="block">{label}</span>
                  {/* Same weight picked or not: an unpicked option's description
                      is exactly the text being read to decide, and `ink-faint`
                      sits under the 4.5:1 text floor. */}
                  {optionDescription(opt) && (
                    <span className="block text-xs mt-0.5 text-ink-muted">
                      {optionDescription(opt)}
                    </span>
                  )}
                </span>
              </li>
            )
          })}
        </ul>
        {freeform.length > 0 && (
          <p className="mt-2 text-sm text-ink">
            <span className="text-xs font-medium text-ink-muted">Your answer: </span>
            {freeform.join(', ')}
          </p>
        )}
        {block.answeredVia && (
          <p data-testid="answered-in-claude-app" className="mt-2 text-xs text-ink-muted">
            Answered in the Claude app
          </p>
        )}
      </div>
    )
  }

  // Armed for chat: structured options collapse to a quiet banner; the user
  // types their reply in the main composer (routed back as the answer).
  if (armedForChat) {
    return (
      <div role="group" aria-labelledby={headerId} className={containerClass}>
        {heading}
        <div className="flex items-center justify-between gap-2 rounded bg-accent-wash px-3 py-2 text-sm text-accent">
          {/* The emoji are decoration: unhidden, a reader prefixes the text with
              "speech balloon" / "writing hand" (#1416, J4). */}
          <span><span aria-hidden="true">💬 </span>Replying in chat — type your message in the composer below.</span>
          <button type="button" onClick={() => onChat?.(block.questionId)} className={cn(hatchBtn, 'flex-shrink-0')}>
            Cancel
          </button>
        </div>
      </div>
    )
  }

  const escapeHatches = (
    <div className="mt-3 border-t border-edge pt-3">
      {writing ? (
        <div className="space-y-2">
          <textarea
            ref={replyRef}
            aria-label="Write a response"
            value={draft}
            onChange={(e) => updateSaved({ text: e.target.value })}
            rows={2}
            placeholder="Type your own answer…"
            className={cn(
              'w-full resize-none rounded-md border border-edge-strong',
              'bg-surface text-ink px-3 py-2 text-sm',
              'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent min-h-target',
            )}
          />
          <button
            type="button"
            onClick={() => {
              const t = draft.trim()
              if (!t) return
              if (grouped) onStage!(block.questionId, { selected: [t], mode: 'freeform' })
              else answer([t], 'freeform')
            }}
            className={cn(
              'rounded px-4 py-2 text-sm font-medium min-h-target',
              'bg-accent text-accent-ink hover:bg-accent/90',
              'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent',
            )}
          >
            {grouped ? 'Set response' : 'Send response'}
          </button>
        </div>
      ) : (
        <div className="flex flex-wrap gap-2">
          <button type="button" onClick={() => updateSaved({ writing: true })} className={hatchBtn}>
            <span aria-hidden="true">✍️ </span>Write a response
          </button>
          {!grouped && (
            <button type="button" onClick={() => onChat?.(block.questionId)} className={hatchBtn}>
              <span aria-hidden="true">💬 </span>Chat about this
            </button>
          )}
        </div>
      )}
    </div>
  )

  if (!block.multiSelect) {
    return (
      <div role="group" aria-labelledby={headerId} className={containerClass}>
        {heading}
        {orphanedNotice}
        {/* Grouped: selectedLabel highlights the staged option ('' = nothing
            staged yet, so no radio is checked). Uncontrolled (undefined): fall
            back to the roving keyboard highlight (activeIndex) as before. */}
        <SingleSelectOptions
          block={block}
          // A resumed reply box owns focus, not the first option.
          autoFocus={autoFocusOptions && !writing}
          onPick={(label) =>
            grouped
              ? onStage!(block.questionId, { selected: [label], mode: 'option' })
              : answer([label])
          }
          selectedLabel={grouped ? (staged?.selected[0] ?? '') : undefined}
        />
        {escapeHatches}
      </div>
    )
  }

  const stagedSet = new Set(staged?.selected ?? [])
  const toggleStaged = (label: string) => {
    const next = new Set(stagedSet)
    if (next.has(label)) next.delete(label)
    else next.add(label)
    onStage!(block.questionId, { selected: Array.from(next), mode: 'option' })
  }
  const toggleLocal = (label: string) => {
    const next = new Set(localChecked)
    if (next.has(label)) next.delete(label)
    else next.add(label)
    updateSaved({ checked: Array.from(next) })
  }

  return (
    <div role="group" aria-labelledby={headerId} className={containerClass}>
      {heading}
      {orphanedNotice}
      <MultiSelectOptions
        block={block}
        autoFocus={autoFocusOptions && !writing}
        checked={grouped ? stagedSet : localChecked}
        onToggle={grouped ? toggleStaged : toggleLocal}
        onSubmit={grouped ? undefined : () => answer(Array.from(localChecked))}
        showSubmit={!grouped}
      />
      {escapeHatches}
    </div>
  )
}
