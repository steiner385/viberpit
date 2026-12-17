import { useRef, useState, useCallback, useEffect, useId, useImperativeHandle, type Ref } from 'react'
import { X, Sparkles, Loader2, ChevronUp } from 'lucide-react'
import { notify } from '@/shell/notify'
import { cn } from '@/lib/utils'
import { useQuickReplies } from '@/api/quickReplies'
import { useSessions } from '@/api/hooks'
import { movingLabel } from '@/api/sessionMove'
import { draftChip, useImageAttachments } from './useImageAttachments'
import { appendShared, useSessionDraft, type DraftAttachment } from './useSessionDraft'
import { AttachmentChips } from './AttachmentChips'
import { CommandPalette, type CommandPaletteHandle } from './CommandPalette'
import { MentionMenu, type MentionMenuHandle, type MentionSource } from './MentionMenu'
import { FileMentionMenu } from './FileMentionMenu'
import { MicButton } from './MicButton'
import { PlusMenu, type PlusMenuEntry } from './PlusMenu'
import { useDictationField } from '@/lib/useDictationField'
import type { Command, QueuedItem, PromptContext } from '@/session/events'
import { statusTier } from '@/session/statusTier'
import { caretLineEdges } from '@/lib/caretLineEdges'
import { fileMentionToken, mentionQueryAt } from '@/lib/mentionQuery'
import { SESSION_COMPOSER_ATTR } from '@/lib/detachKeyGuard'

interface Props {
  status: { state: string; count: number }
  onPrompt: (text: string, attachmentIds: string[], context?: PromptContext, replySource?: 'suggested') => void
  /** Stop the live turn. Omitted (a remote session — nothing ViberPit can interrupt),
   *  the busy row has no Stop button. */
  onInterrupt?: () => void
  /** "Send now" while busy: stop the live turn and run this draft next instead of
   *  queueing it. Returns false when the frame could not be sent (draft is kept). */
  onInterruptAndPrompt?: (text: string, attachmentIds: string[], replySource?: 'suggested') => boolean
  queued?: QueuedItem[]
  onCancelQueued?: (index: number) => void
  /** Stop the live turn and run queued item `index` next. Omitted, the queued cards
   *  have no Send now button. */
  onSendQueuedNow?: (index: number) => void
  chatArmed?: boolean
  commands?: Command[]
  onCommand?: (name: string, args: string) => void
  /** Auto-focus the textarea when this changes / on mount (mirrors DispatchBar). */
  autoFocusKey?: unknown
  suggestions?: string[]
  /** Sparkle (✨): generate a fresh next-prompt via the LLM. Resolves to the
   *  suggestion strings; the Composer sends the top one. */
  onRequestSuggestions?: () => Promise<string[]>
  history?: string[]
  sessionId?: string
  /** Called while the user types — drives autopilot human-deference (throttled in the ws client). */
  onActivity?: () => void
  /** Prefill a suggested draft from outside (e.g. a NoticeCard's "Ask about it"). A fresh object
   *  each time — even identical text twice in a row — so the effect re-fires; the user
   *  can still edit or clear it before sending. */
  externalDraft?: { text: string } | null
  /** `@` session mentions the composer can insert as `[title](/sessions/<id>)`. With
   *  neither this nor `fileMentionSessionId`, typing `@` is plain text. */
  mentionSource?: MentionSource[]
  /** The session whose worktree files the `@` menu offers (D-7), inserted as `@<path> `.
   *  Only the session composer supplies it, and only for a session with a `cwd`; the
   *  assistant drawer stays sessions-only. */
  fileMentionSessionId?: string
  /** This is the open session's composer (not the assistant drawer's): marks the
   *  textarea so Esc-stops-the-turn fires through its draft (`lib/detachKeyGuard`). */
  sessionComposer?: boolean
  /** Imperative attach for a transcript path's "Attach as @" (D-7), handed to the
   *  shell's bridge (`shell/sessionGestures`) by the dock's composer. */
  attachRef?: Ref<ComposerAttach>
  /** More `+` menu entries after Attach and Slash commands — the session composer's
   *  Style › submenu (D-16a). */
  extraPlusEntries?: readonly PlusMenuEntry[]
  /** A sent prompt the server did not deliver and will not retry (a `promptAck`
   *  `failed`: a refused app command, or a session that could not be woken). A fresh
   *  object each time; its text goes back into the box — into an empty box as is,
   *  else below the draft after a blank line — so nothing typed is lost. */
  returnedDraft?: { text: string } | null
  /** False: text only — no Attach entry, and pasted/dropped files are ignored (a
   *  remote session's prompt endpoint takes text, never attachment ids). */
  allowAttachments?: boolean
  /** False when something renders BELOW the composer (the session prompt row): the
   *  safe-area inset belongs to whatever paints the bottom edge, and the row would
   *  otherwise sit in the home-indicator band under a padded composer (#1416, D3). */
  insetBottom?: boolean
}

/** What the composer lets the transcript do to its draft (D-7). */
export interface ComposerAttach {
  /** Append `path`'s `@` mention to the draft and focus it, caret after the mention. */
  attachFile: (path: string) => void
  /** Replace the draft with `text`, caret at its end — Edit & resend's prompt (D-9). */
  setDraft: (text: string) => void
  /** The draft's current text (Edit & resend warns before replacing it). */
  draftText: () => string
  /** Add a share to the draft — text via `appendShared`, uploaded attachments up to
   *  `MAX_IMAGES` — and focus it. Returns how many attachments were refused. */
  addShared: (text: string, attachments: DraftAttachment[]) => number
}

export function Composer({ status, onPrompt, onInterrupt, onInterruptAndPrompt, queued, onCancelQueued, onSendQueuedNow, chatArmed, commands = [], onCommand, autoFocusKey, suggestions, onRequestSuggestions, history = [], sessionId, onActivity, externalDraft, mentionSource, fileMentionSessionId, sessionComposer = false, attachRef, extraPlusEntries = [], returnedDraft = null, allowAttachments = true, insetBottom = true }: Props) {
  const { replies, statusText: repliesStatus } = useQuickReplies()
  const draft = useSessionDraft(sessionId)
  const [text, setText] = useState(draft.initial.text)
  const [menuOpen, setMenuOpen] = useState(false)
  const [generating, setGenerating] = useState(false)
  const suggestedDraft = useRef<string | null>(draft.initial.replySource === 'suggested' ? draft.initial.text : null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const fileRef = useRef<HTMLInputElement>(null)
  const paletteRef = useRef<CommandPaletteHandle>(null)
  const mentionRef = useRef<MentionMenuHandle>(null)
  // Caret position, tracked only for the mention trigger — unlike the slash palette
  // (whole-text-anchored at position 0), a mention can open mid-message, so finding
  // its query needs to know where the cursor actually is.
  const [caretPos, setCaret] = useState(0)
  const isWorking = statusTier(status.state) === 'busy'
  // Engine-aware attachment gating (Codex has no PDF ingestion path — see
  // useImageAttachments.ts). Looked up from the sessions list cache rather
  // than threaded as a prop: SessionRuntime carries no engine field, and this
  // query is already warm everywhere the Composer mounts.
  const { data: sessions = [] } = useSessions()
  const sessionRecord = sessions.find((s) => s.id === sessionId)
  const engine = sessionRecord?.engine
  // Between hosts (D-17): every send would answer 409 SESSION_MOVING, so the button
  // says so and nothing is sent — the draft stays in the box for after the move.
  const movingTo = sessionRecord?.movingTo ?? null
  const att = useImageAttachments(draft.initial.attachments.map(draftChip), { engine })
  const { adopt } = att

  // Persist the unsent draft so it survives navigation (the Composer remounts
  // per session via the session-keyed runtime provider).
  useEffect(() => {
    const attachments: DraftAttachment[] = att.attachments
      .filter((a) => !a.error && a.id)
      .map((a) => ({ id: a.id as string, mime: a.mime, name: a.name }))
    draft.save({ text, attachments, ...(suggestedDraft.current === text ? { replySource: 'suggested' as const } : {}) })
  }, [text, att.attachments, draft])
  const voice = useDictationField({ value: text, setValue: setText, textareaRef })
  const slash = text.startsWith('/') && !text.includes('\n')
  const afterSlash = slash ? text.slice(1) : ''
  // The palette is the keyboard owner only while the user is still typing the
  // command NAME (no space yet). Once a space is typed they're entering args, so
  // Enter must submit the command (with its args) instead of re-selecting from
  // the palette — otherwise the trailing text is silently dropped.
  const typingCommand = slash && !/\s/.test(afterSlash)
  // Esc dismisses the palette for the exact text it was dismissed at; the next
  // keystroke reopens it. The palette must CONSUME that Esc (and close), or the
  // shell's Esc-stops-the-turn row would fire underneath an open menu.
  const [dismissedSlashAt, setDismissedSlashAt] = useState<string | null>(null)
  const pickingCommand = typingCommand && text !== dismissedSlashAt
  const slashQuery = afterSlash.split(/\s+/)[0] ?? ''

  // `@` mentions: sessions (assistant drawer; session composer) and worktree files
  // (session composer with a cwd). Off only while a slash command's NAME is being
  // typed — the palette owns the keyboard then. A command's ARGS may hold `@path`
  // (Claude Code resolves it there too), so `/review @src/foo.ts` opens the menu.
  const mentionsOn = mentionSource !== undefined || fileMentionSessionId !== undefined
  const mentionQuery = !typingCommand && mentionsOn ? mentionQueryAt(text, caretPos) : null
  // The `@` position the current query is anchored to — Esc records it here so the
  // SAME mention attempt stays dismissed across further keystrokes; a fresh `@`
  // elsewhere has a different start and reopens. Cleared in handleChange (not an
  // effect) the moment there is no active query to be dismissed FROM.
  const mentionStart = mentionQuery !== null ? caretPos - mentionQuery.length - 1 : null
  const [dismissedMentionAt, setDismissedMentionAt] = useState<number | null>(null)
  const pickingMention = mentionQuery !== null && mentionStart !== dismissedMentionAt
  // The textarea keeps focus while the menu is up, so it carries the listbox's ARIA:
  // aria-controls / aria-activedescendant (the highlighted option) while it is shown.
  const mentionListboxId = useId()
  const [mentionActiveId, setMentionActiveId] = useState<string | undefined>(undefined)
  const [mentionVisible, setMentionVisible] = useState(false)
  const mentionExpanded = pickingMention && mentionVisible

  const ghost =
    !isWorking && text === '' && suggestions && suggestions.length > 0
      ? suggestions[0]
      : null

  // History recall: histPos 0 = live draft; N = N-th entry counting back from newest.
  // Stored in a ref (not state) because it is only read in event handlers and
  // does not directly drive any rendered output — setText drives the display.
  const histPosRef = useRef(0)
  const draftRef = useRef('')
  const caretToEndRef = useRef(false)
  // A specific caret target for the next text-driven layout pass (mention insertion
  // lands mid-string, not at the end) — null means "no pending target".
  const pendingCaretRef = useRef<number | null>(null)

  // Focus the prompt on mount (and when the active session changes) so the user
  // can start typing immediately on entering a session. Also reset recall state.
  useEffect(() => {
    textareaRef.current?.focus()
    histPosRef.current = 0
    draftRef.current = ''
  }, [autoFocusKey])

  // After a programmatic recall or mention insertion, grow the box and place the
  // caret — at the end for a recall, at the insertion point for a mention.
  useEffect(() => {
    if (!caretToEndRef.current && pendingCaretRef.current === null) return
    const el = textareaRef.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, 192)}px`
    const pos = pendingCaretRef.current ?? el.value.length
    el.focus()
    el.setSelectionRange(pos, pos)
    caretToEndRef.current = false
    pendingCaretRef.current = null
  }, [text])

  const recallTo = useCallback((pos: number, value: string) => {
    caretToEndRef.current = true
    histPosRef.current = pos
    setText(value)
  }, [])

  // External prefill (e.g. a NoticeCard's "Ask about it"). Runs whenever the caller
  // hands in a new object — including the identical text twice — which is why
  // `externalDraft` itself, not its text, is the dependency.
  useEffect(() => {
    if (!externalDraft) return
    suggestedDraft.current = externalDraft.text
    // eslint-disable-next-line react-hooks/set-state-in-effect -- overwrite the draft the moment a new prefill arrives
    recallTo(0, externalDraft.text)
    textareaRef.current?.focus()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [externalDraft])

  // A returned prompt (see `returnedDraft`) fills an EMPTY box as is. A box that
  // already holds text (a draft typed since, or an earlier returned prompt) keeps it
  // and gets this one below, after a blank line — never overwritten, never dropped.
  // Keyed on the object, like `externalDraft`; one already there at mount was
  // returned to an earlier mount, not this one.
  const seenReturned = useRef(returnedDraft)
  useEffect(() => {
    if (returnedDraft === seenReturned.current) return
    seenReturned.current = returnedDraft
    if (!returnedDraft) return
    suggestedDraft.current = null
    // eslint-disable-next-line react-hooks/set-state-in-effect -- refill the box the moment a prompt comes back
    recallTo(0, appendShared(text, returnedDraft.text))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [returnedDraft])

  // Auto-grow textarea: reset height then set to scrollHeight (capped at 8 rows ~192px)
  function handleChange(e: React.ChangeEvent<HTMLTextAreaElement>) {
    if (histPosRef.current !== 0) histPosRef.current = 0
    suggestedDraft.current = null
    const value = e.target.value
    const nextCaret = e.target.selectionStart ?? value.length
    setText(value)
    setCaret(nextCaret)
    // A dismissed mention only stays dismissed for its OWN query; once there is no
    // active query at all (the user moved on), clear the marker so the next `@`
    // — even at the same buffer position — opens normally.
    if (mentionsOn && dismissedMentionAt !== null && mentionQueryAt(value, nextCaret) === null) {
      setDismissedMentionAt(null)
    }
    // Any edit ends a palette dismissal, so backspacing to the dismissed text reopens it.
    if (dismissedSlashAt !== null && value !== dismissedSlashAt) setDismissedSlashAt(null)
    onActivity?.()
    const el = e.target
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, 192)}px`
  }

  // Replace the active `@query` (from its `@` up to the caret) with the mention
  // token and land the caret right after its trailing space — mirrors the ghost
  // suggestion's prefill() in spirit, but at an arbitrary offset rather than the end.
  const replaceMentionQuery = useCallback((inserted: string) => {
    const query = mentionQueryAt(text, caretPos)
    if (query === null) return
    const start = caretPos - query.length - 1
    const newCaret = start + inserted.length
    pendingCaretRef.current = newCaret
    setCaret(newCaret)
    setText(text.slice(0, start) + inserted + text.slice(caretPos))
  }, [text, caretPos])
  const insertMention = useCallback(
    (session: MentionSource) => replaceMentionQuery(`[${session.title}](/sessions/${session.id}) `),
    [replaceMentionQuery],
  )
  // A file goes in as `@<path> ` — the CLI resolves the path against the worktree
  // (quoted when it holds whitespace; see `fileMentionToken`).
  const insertFileMention = useCallback(
    (path: string) => replaceMentionQuery(`${fileMentionToken(path)} `),
    [replaceMentionQuery],
  )
  // A transcript path's "Attach as @" appends the same token after the draft (one
  // space from any text before it) and lands the caret after it.
  useImperativeHandle(attachRef, () => {
    const setDraft = (next: string) => {
      suggestedDraft.current = null
      pendingCaretRef.current = next.length
      setCaret(next.length)
      setText(next)
    }
    return {
      attachFile: (path: string) => {
        const sep = text === '' || /\s$/.test(text) ? '' : ' '
        setDraft(`${text}${sep}${fileMentionToken(path)} `)
      },
      setDraft,
      draftText: () => text,
      addShared: (shared, refs) => {
        setDraft(appendShared(text, shared))
        textareaRef.current?.focus()
        return adopt(refs)
      },
    }
  }, [text, adopt])

  const runCommandFromText = useCallback((raw: string): boolean => {
    if (!raw.startsWith('/') || raw.includes('\n')) return false
    const m = raw.slice(1).match(/^(\S+)\s*(.*)$/)
    if (!m) return false
    const known = commands.find((c) => c.name === m[1])
    if (!known) return false
    onCommand?.(known.name, m[2] ?? '')
    return true
  }, [commands, onCommand])

  const clearDraft = useCallback((clearAttachments: boolean) => {
    suggestedDraft.current = null
    setText(''); if (clearAttachments) att.clear(); draft.clear()
    histPosRef.current = 0; draftRef.current = ''
    if (textareaRef.current) textareaRef.current.style.height = 'auto'
  }, [att, draft])

  const submit = useCallback(() => {
    if (movingTo) return
    const trimmed = text.trim()
    const refs = att.refs()
    if (!trimmed && refs.length === 0) return
    if (refs.length === 0 && runCommandFromText(trimmed)) {
      clearDraft(false); return
    }
    if (suggestedDraft.current === text) onPrompt(trimmed, refs, undefined, 'suggested')
    else onPrompt(trimmed, refs)
    clearDraft(true)
  }, [text, onPrompt, att, runCommandFromText, clearDraft, movingTo])

  // "Send now": interrupt the live turn and post the draft as the next turn. The
  // draft is only cleared once the frame actually left the browser — a closed
  // socket rejects control frames (#505), and the user's text must survive that.
  // A known slash command runs as a command, exactly as `submit` runs it — it must
  // never interrupt the turn and reach the engine as literal text.
  const submitNow = useCallback(() => {
    if (!onInterruptAndPrompt || movingTo) return
    const trimmed = text.trim()
    const refs = att.refs()
    if (!trimmed && refs.length === 0) return
    if (refs.length === 0 && runCommandFromText(trimmed)) {
      clearDraft(false); return
    }
    const sent = suggestedDraft.current === text
      ? onInterruptAndPrompt(trimmed, refs, 'suggested') : onInterruptAndPrompt(trimmed, refs)
    if (!sent) return
    clearDraft(true)
  }, [text, onInterruptAndPrompt, att, runCommandFromText, clearDraft, movingTo])
  const canSendNow = isWorking && !chatArmed && onInterruptAndPrompt !== undefined

  const prefill = useCallback((value: string) => {
    suggestedDraft.current = value
    setText(value)
    const el = textareaRef.current
    if (el) {
      el.focus()
      el.style.height = 'auto'
      el.style.height = `${Math.min(el.scrollHeight, 192)}px`
    }
  }, [])

  const showResume = !isWorking && text === ''

  const play = useCallback(async () => {
    // Sparkle (✨) ALWAYS asks the LLM for a fresh next-prompt and sends the top
    // result. Cached suggestions and learned replies live in the dropdown.
    // The backend generates from the live driver, or from the
    // transcript for a detached/idle session. When the model returns nothing we
    // hint at the dropdown rather than silently sending "continue".
    if (!onRequestSuggestions || generating) return
    setGenerating(true)
    try {
      const items = await onRequestSuggestions()
      if (items.length > 0) {
        onPrompt(items[0], [], undefined, 'suggested')
      } else {
        notify.info('No suggestion right now — pick a quick reply from the menu.')
      }
    } catch {
      notify.error('Could not generate a suggestion.')
    } finally {
      setGenerating(false)
    }
  }, [onRequestSuggestions, generating, onPrompt])

  function handlePaste(e: React.ClipboardEvent) {
    if (!allowAttachments) return
    const files = Array.from(e.clipboardData?.files || [])
    if (files.length) { e.preventDefault(); void att.addFiles(files) }
  }

  function handleDrop(e: React.DragEvent) {
    if (!allowAttachments) return
    const files = Array.from(e.dataTransfer?.files || [])
    if (files.length) { e.preventDefault(); void att.addFiles(files) }
  }

  function handleKeyDown(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (ghost && ((e.key === 'Tab' && !e.shiftKey) || e.key === 'ArrowRight')) {
      e.preventDefault()
      prefill(ghost)
      return
    }
    if (pickingCommand && paletteRef.current?.handleKeyDown(e)) return
    if (!pickingCommand && pickingMention && mentionRef.current?.handleKeyDown(e)) return

    // Never with Alt: Alt+↑/↓ jump the transcript between prompts (the shell's
    // `transcript.promptPrev/Next`), and recalling here would `preventDefault`
    // the key, which makes the shell's dispatcher skip it.
    if (!e.altKey && !pickingCommand && !pickingMention && (e.key === 'ArrowUp' || e.key === 'ArrowDown') && history.length > 0) {
      const el = e.currentTarget
      const caret = el.selectionStart ?? 0
      const empty = text === ''
      const { atFirstLine, atLastLine } = caretLineEdges(text, caret)
      if (e.key === 'ArrowUp' && (empty || atFirstLine) && histPosRef.current < history.length) {
        if (histPosRef.current === 0) draftRef.current = text
        e.preventDefault()
        recallTo(histPosRef.current + 1, history[history.length - (histPosRef.current + 1)])
        return
      }
      if (e.key === 'ArrowDown' && (empty || atLastLine) && histPosRef.current > 0) {
        const pos = histPosRef.current - 1
        e.preventDefault()
        recallTo(pos, pos === 0 ? draftRef.current : history[history.length - pos])
        return
      }
    }

    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault()
      // Ctrl/Cmd+Enter while a turn is busy = "Send now" (interrupt and post);
      // plain Enter keeps queueing behind the turn.
      if ((e.ctrlKey || e.metaKey) && canSendNow) submitNow()
      else submit()
    }
    // Shift+Enter: let the browser insert a newline naturally (no action needed)
  }

  // The + menu (D-14): Attach and the slash palette. Presets apply at creation, so
  // they are the dispatch bar's alone. "Slash commands" seeds the `/` the palette
  // opens on — only into an empty (or blank) box, never over a typed draft, which
  // it just focuses — re-armed even if Esc dismissed it at that text before.
  const plusEntries: PlusMenuEntry[] = [
    ...(allowAttachments ? [{ id: 'attach', label: 'Attach file', run: () => fileRef.current?.click() }] : []),
    ...(commands.length > 0 ? [{
      id: 'slash', label: 'Slash commands',
      run: () => {
        if (text.trim() === '') {
          setDismissedSlashAt(null)
          setText('/')
        }
        textareaRef.current?.focus()
      },
    }] : []),
    ...extraPlusEntries,
  ]

  return (
    <div
      className={cn(
        // `@container`: the prompt row below folds to two rows on a narrow
        // dock. The container has to be an ANCESTOR of everything that queries
        // it — the row's own `@max-md:justify-end` would look past the row.
        '@container flex flex-col gap-2 px-3 py-2',
        'border-t border-edge',
        'bg-surface',
      )}
      // Clear the mobile gesture/home bar: `h-dvh` extends behind it on
      // edge-to-edge browsers, so without this the composer's last row is
      // painted under the system bar and looks cut off. env() is 0 on desktop.
      style={insetBottom ? { paddingBottom: 'calc(0.5rem + env(safe-area-inset-bottom))' } : undefined}
      onDrop={handleDrop}
      onDragOver={(e) => e.preventDefault()}
    >
      {/* Queued strip — shown only when there are queued items */}
      {queued && queued.length > 0 && (
        <div className="flex flex-col gap-1">
          {queued.map((item, index) => (
            <div
              key={`${index}-${item.text.slice(0, 20)}`}
              className={cn(
                'flex items-center justify-between gap-2 px-2 py-1 rounded',
                'bg-surface-raised text-ink-muted text-xs',
              )}
            >
              <div className="flex items-center gap-1.5 flex-1 min-w-0">
                {item.images.map((img, i) => (
                  <img
                    key={i}
                    src={img.url}
                    alt={img.name || 'attachment'}
                    className="h-8 w-8 rounded object-cover flex-shrink-0"
                  />
                ))}
                <span className="truncate flex-1">
                  {item.text.length > 80 ? item.text.slice(0, 80) + '…' : item.text}
                </span>
              </div>
              {isWorking && onSendQueuedNow && (
                <button
                  type="button"
                  aria-label="Send queued prompt now (interrupt the current turn)"
                  title="Stop the current turn and send this now"
                  onClick={() => onSendQueuedNow(index)}
                  className={cn(
                    'flex-shrink-0 rounded-md px-2 text-xs font-medium min-h-target',
                    'text-warning hover:bg-warning/10',
                    'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-warning',
                  )}
                >
                  Send now
                </button>
              )}
              <button
                type="button"
                aria-label="Cancel queued prompt"
                onClick={() => onCancelQueued?.(index)}
                className={cn(
                  'flex-shrink-0 flex items-center justify-center min-h-target min-w-target',
                  'text-ink-muted hover:text-danger',
                  'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent',
                )}
              >
                <X size={16} aria-hidden="true" />
              </button>
            </div>
          ))}
        </div>
      )}

      <AttachmentChips attachments={att.attachments} onRemove={att.remove} />

      {/* The prompt row. In a pane under 28rem it becomes TWO rows (2026-09-29
          re-critique, phone composer 129px wide): the textarea takes the full
          first row (`@max-md:basis-full` below) and mic, attach, ✦ and Send wrap
          to a second row, right-aligned into the thumb zone. Keyed on the dock's
          own width (the root is the `@container`), so the assistant drawer's
          composer gets the same treatment and a wide dock keeps its single row. */}
      <div className="relative flex flex-wrap items-end gap-2 @max-md:justify-end">
        {pickingCommand && (
          <CommandPalette
            ref={paletteRef}
            commands={commands}
            query={slashQuery}
            onSelect={(c) => { if (c.argumentHint) { setText(`/${c.name} `) } else { onCommand?.(c.name, ''); setText('') } }}
            onComplete={(c) => setText(`/${c.name} `)}
            onDismiss={() => setDismissedSlashAt(text)}
          />
        )}
        {pickingMention && (fileMentionSessionId !== undefined ? (
          <FileMentionMenu
            ref={mentionRef}
            sessionId={fileMentionSessionId}
            sessions={mentionSource ?? []}
            query={mentionQuery ?? ''}
            onSelect={insertMention}
            onSelectFile={insertFileMention}
            onDismiss={() => setDismissedMentionAt(mentionStart)}
            onActiveChange={setMentionActiveId}
            listboxId={mentionListboxId}
            onVisibleChange={setMentionVisible}
          />
        ) : (
          <MentionMenu
            ref={mentionRef}
            sessions={mentionSource ?? []}
            query={mentionQuery ?? ''}
            onSelect={insertMention}
            onDismiss={() => setDismissedMentionAt(mentionStart)}
            onActiveChange={setMentionActiveId}
            listboxId={mentionListboxId}
            onVisibleChange={setMentionVisible}
          />
        ))}
        <div className="relative flex-1 @max-md:basis-full">
          <textarea
            ref={textareaRef}
            aria-label="Message"
            {...(sessionComposer ? { [SESSION_COMPOSER_ATTR]: '' } : {})}
            // No aria-expanded: axe (aria-allowed-attr) rejects it on a textbox, and making
            // the textarea a combobox would change its role for every consumer.
            aria-autocomplete={mentionsOn ? 'list' : undefined}
            aria-controls={mentionExpanded ? mentionListboxId : undefined}
            aria-activedescendant={mentionExpanded ? mentionActiveId : undefined}
            value={text}
            onChange={handleChange}
            onKeyDown={handleKeyDown}
            onPaste={handlePaste}
            rows={1}
            placeholder={ghost ? '' : (chatArmed ? 'Reply in chat…' : 'Send a message…')}
            className={cn(
              // `block` removes the default inline-block baseline gap: as an inline element the
              // textarea sits on its wrapper's text baseline, leaving ~6px of line-box descent
              // below it, so `items-end` on the row aligned the wrapper (not the textarea) and the
              // box rode high above the send/mic buttons.
              'block w-full resize-none rounded-md border border-edge-strong',
              'bg-surface text-ink',
              'px-3 py-2 text-sm',
              'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent',
              'min-h-target overflow-y-auto',
            )}
            style={{ maxHeight: '192px' }}
          />
          {ghost && (
            // Tap-to-accept: soft keyboards have no Tab/→, so the overlay itself is the
            // touch affordance. Keyboard users still accept via Tab/→ in handleKeyDown
            // (which fires while the textarea keeps focus); tabIndex -1 keeps this button
            // out of the tab order so it doesn't add a second stop or steal that flow.
            <button
              type="button"
              data-testid="ghost-suggestion"
              tabIndex={-1}
              aria-label={`Use suggestion: ${ghost}`}
              onClick={() => prefill(ghost)}
              className={cn(
                'absolute inset-0 flex items-center justify-between gap-2 text-left',
                'px-3 py-2 text-sm focus-visible:outline-none',
              )}
            >
              <span className="truncate text-ink-muted">{ghost}</span>
              <span className={cn(
                'flex-shrink-0 rounded border px-1 text-2xs leading-tight',
                'border-edge-strong text-ink-muted',
              )}>
                ⇥ Tab
              </span>
            </button>
          )}
        </div>

        <MicButton
          supported={voice.supported}
          listening={voice.listening}
          error={voice.error}
          onToggle={voice.toggle}
        />

        {/* Programmatic picker only — the labelled control is the + menu's
            "Attach file". Kept out of the a11y tree (and out of the tab
            order, which `aria-hidden` on a focusable element would otherwise
            break) so it is not announced as an unlabelled form field: `hidden`
            is a class, and axe under jsdom sees no stylesheet. */}
        <input
          ref={fileRef}
          type="file"
          accept="image/*,application/pdf,text/plain,text/csv,application/json,application/zip,.zip"
          multiple
          tabIndex={-1}
          aria-hidden="true"
          className="hidden"
          onChange={(e) => { if (e.target.files) void att.addFiles(e.target.files); e.target.value = '' }}
        />
        <PlusMenu entries={plusEntries} />

        {showResume && (
          <div className="relative flex items-center">
            {/* The sparkle needs a generator; a composer without one keeps the quick-reply menu. */}
            {onRequestSuggestions && (
              <button
                type="button"
                aria-label="Resume (generate the next step with AI)"
                aria-busy={generating}
                disabled={generating}
                title="Resume — generate the next step with AI"
                onClick={() => void play()}
                className={cn(
                  'flex-shrink-0 rounded-md px-3 py-2 text-sm font-medium min-h-target',
                  'bg-success-strong text-on-strong hover:bg-success-strong/90 disabled:opacity-70',
                  'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-success',
                )}
              >
                {generating
                  ? <Loader2 size={16} aria-hidden="true" className="animate-spin" />
                  : <Sparkles size={16} aria-hidden="true" />}
              </button>
            )}
            <button
              type="button"
              aria-label="Quick replies"
              aria-haspopup="menu"
              aria-expanded={menuOpen}
              onClick={() => setMenuOpen((o) => !o)}
              className={cn(
                'flex-shrink-0 rounded-md px-1 py-2 min-h-target text-success',
                'hover:bg-success-wash',
                'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-success',
              )}
            >
              <ChevronUp size={16} aria-hidden="true" />
            </button>
            {menuOpen && (
              <div
                role="menu"
                className={cn(
                  'absolute bottom-full right-0 mb-1 min-w-[12rem] max-w-xs z-sticky',
                  'rounded-md border border-edge',
                  'bg-surface shadow-lg py-1',
                )}
              >
                {/* Dynamic section: the backend's cached context suggestions. The
                    sparkle generates fresh on tap, so none is "already sent" — show
                    them all here. Empty for most sessions. */}
                {(suggestions ?? []).map((s, i) => (
                  <button
                    key={`suggestion-${i}`}
                    type="button"
                    role="menuitem"
                    onClick={() => { setMenuOpen(false); onPrompt(s, [], undefined, 'suggested') }}
                    className={cn(
                      'block w-full truncate px-3 py-2 text-left text-sm',
                      'hover:bg-surface-raised',
                    )}
                  >
                    {s}
                  </button>
                ))}
                {(suggestions?.length ?? 0) > 0 && (
                  <div role="separator" className="my-1 border-t border-edge" />
                )}
                {/* Personal replies learned across sessions. */}
                {repliesStatus && <p role="status" className="px-3 py-2 text-sm text-ink-muted">{repliesStatus}</p>}
                {replies.map((reply) => (
                  <button
                    key={reply}
                    type="button"
                    role="menuitem"
                    onClick={() => { setMenuOpen(false); onPrompt(reply, [], undefined, 'suggested') }}
                    className={cn(
                      'block w-full truncate px-3 py-2 text-left text-sm',
                      'hover:bg-surface-raised',
                    )}
                  >
                    {reply}
                  </button>
                ))}
              </div>
            )}
          </div>
        )}

        {chatArmed ? (
          <button
            type="button"
            aria-label="Send reply"
            title="Answers the pending question and continues in chat"
            onClick={submit}
            className={cn(
              'flex-shrink-0 rounded-md px-3 py-2 text-sm font-medium min-h-target',
              'bg-accent text-accent-ink hover:bg-accent/90',
              'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent',
            )}
          >
            Reply
          </button>
        ) : isWorking ? (
          <>
            <button
              type="button"
              aria-label="Queue message"
              title="Will send after the current turn"
              onClick={submit}
              className={cn(
                'flex-shrink-0 rounded-md px-3 py-2 text-sm font-medium min-h-target',
                'bg-accent text-accent-ink hover:bg-accent/90',
                'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent',
              )}
            >
              Queue
            </button>
            {canSendNow && (
              <button
                type="button"
                aria-label="Send now (interrupt the current turn)"
                title="Stop the current turn and send this now (Ctrl+Enter)"
                onClick={submitNow}
                className={cn(
                  'flex-shrink-0 rounded-md px-3 py-2 text-sm font-medium min-h-target',
                  'bg-warning-strong text-on-strong hover:bg-warning-strong/90',
                  'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-warning',
                )}
              >
                Send now
              </button>
            )}
            {onInterrupt && (
              <button
                type="button"
                aria-label="Stop current turn"
                onClick={onInterrupt}
                className={cn(
                  'flex-shrink-0 rounded-md px-3 py-2 text-sm font-medium min-h-target',
                  'bg-danger-strong text-on-strong hover:bg-danger-strong/90',
                  'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent',
                )}
              >
                Stop
              </button>
            )}
          </>
        ) : (
          // Between hosts (D-17) the session is idle, so this is the only button a
          // move can meet: it reads "Moving…" and is disabled until the move settles.
          <button
            type="button"
            aria-label={movingTo ? undefined : 'Send message'}
            title={movingTo ? movingLabel(movingTo) : undefined}
            disabled={!!movingTo}
            onClick={submit}
            className={cn(
              'flex-shrink-0 rounded-md px-3 py-2 text-sm font-medium min-h-target',
              'bg-accent text-accent-ink hover:bg-accent/90 disabled:opacity-50 disabled:cursor-not-allowed',
              'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent',
            )}
          >
            {movingTo ? 'Moving…' : 'Send'}
          </button>
        )}
      </div>
    </div>
  )
}
