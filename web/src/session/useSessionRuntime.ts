/**
 * useSessionRuntime — the live runtime for a single session.
 *
 * Lifts the socket wiring, transcript reducer, derived status-strip data, and
 * action handlers out of the SessionView component so they can be shared between
 * the mobile full-screen SessionView and the desktop master-detail layout (where
 * the transcript body and the message composer live in separate parts of the tree).
 *
 * Behavior mirrors what SessionView previously did inline.
 */

import { useQueryClient } from '@tanstack/react-query'
import { useEffect, useMemo, useReducer, useState, useCallback, useRef } from 'react'
import { useSessionSocket, type PromptSendResult } from '@/ws/client'
import type {
  ConnectionState, SocketChannel, WsRotatedMsg, WsErrorMsg, WsPromptAckMsg, WsPromptRejectedMsg,
} from '@/ws/client'
import { PROMPT_ACK_TIMEOUT_MS } from '@/session/promptStage'
import { transcriptReducer, initialTranscript, selectAskTurns } from '@/session/reducer'
import type { TranscriptState } from '@/session/reducer'
import type { SessionEvent, Command, PromptContext, MemoryFile } from '@/session/events'
import { selectBackgroundWork, type BackgroundWorkView, selectSubAgents, selectVisibleTurns, selectVisibleSubAgents } from '@/session/selectors'
import { remainingContextPct, remainingFromContextUsage } from '@/lib/contextWindow'
import { QK, useSessions, useAccounts, useSettings } from '@/api/hooks'
import { isPreSpawnStatus } from '@/api/types'
import type { UsageWindow, RulePreview, GrantResult, RuleScope } from '@/api/types'
import { api, apiErrorCode, apiErrorDetail } from '@/api/client'
import { usageWindows } from '@/lib/usageWindows'
import type { ToolDetailMode } from '@/session/groupBlocks'
import { nextViewMode, resolveViewMode, type TranscriptViewMode } from '@/session/viewMode'
import { fetchOlderTurns } from '@/api/transcript'

/** How long an ask held across a replay waits for the server to re-send it (see the
 *  reducer's `heldAsks`); the re-send normally follows replayComplete within ms. */
export const HELD_ASK_GRACE_MS = 5_000

// Dispatch payload for attached images: the DB-backed attachment ids.
export type AttachmentIds = string[]

/** A client command's overlay result: `/help`, `/context` or `/mcp` (data `{ servers }`). */
export interface CommandResultView {
  render: 'help' | 'context' | 'mcp'
  data: unknown
}

export interface SessionRuntime {
  sessionId: string
  state: TranscriptState
  mode: string
  /** Requested change awaiting a native acknowledgement; never the effective mode. */
  pendingMode?: string | null
  /** Resolved from the Settings through the current `viewMode` (`session/viewMode.ts`). */
  toolDetailMode: ToolDetailMode
  thinkingCollapsed: boolean
  /** The transcript view mode — per session, never persisted, Normal on every session open. */
  viewMode: TranscriptViewMode
  setViewMode: (mode: TranscriptViewMode) => void
  /** Advance Normal → Thinking → Verbose → Normal (Ctrl/⌘+O). */
  cycleViewMode: () => void
  /** Bumps on every view-mode change. Blocks take it as `resetKey`, so a mode change
   *  re-applies the mode's defaults over a manual toggle; later toggles stick. */
  viewModeEpoch: number
  connectionState: ConnectionState
  /** Re-send the attach frame for this session (used to recover a stuck load). */
  reattach: () => void
  /** Drop rewind `rewindId`'s divider: the server said its undo expired (D-9). */
  dismissRewind: (rewindId: string) => void
  title: string
  /** The reckoned goal autopilot drives toward (effective_goal resolver), for the header. */
  goal: string | null
  /** Where the reckoned goal came from: "explicit" | "inferred" | "initial_prompt". */
  goalSource: string | null
  account: string
  /** The model the user CHOSE for this session (record alias, e.g. "opus"); null =
   *  account default. Optimistically reflects a pick until the record catches up. */
  model: string | null
  /** True while a "switch after this turn" change waits for the in-flight turn to end. */
  modelPending: boolean
  /** The model actually producing (SDK id, e.g. "claude-opus-4-8") — launch model,
   *  refreshed per turn. Read-only: after a switch it lags `model` by one turn. */
  liveModel: string | null
  /** The account's quota WINDOWS, in provider order. Null when the read failed
   *  or no account is attached; an empty list is impossible (an unavailable
   *  snapshot has no windows, so it reads as null here). */
  quota: UsageWindow[] | null
  contextPct: number | null
  /** The memory files the CLI loaded, in its order (D-13), from the same `contextUsage`
   *  frame as `contextPct`; null when the engine has reported none (Codex). */
  memoryFiles: MemoryFile[] | null
  /** The next-prompt suggestions every reply affordance renders from — the ghost
   *  placeholder, the quick-reply menu, the pinned Your-turn/Handed-back chips.
   *  Live `suggestions` events win; a detached session never received one, so
   *  it falls back to the record cache (`Session.latestSuggestions`, the same
   *  source the list card's chips use). ONE derivation, here, so no consumer can
   *  show a different set than its neighbour (2026-09-29 critique, H4). */
  suggestions: string[]
  subAgents: ReturnType<typeof selectSubAgents>
  /** Open background work — the shells / Monitors / wakeup a "Waiting…" session waits on (#2635). Live events win; the record snapshot covers reload. */
  backgroundWork: BackgroundWorkView
  hasOpenAction: boolean
  /** Question currently armed for a free-flowing chat reply (next prompt answers it), or null. */
  armedQuestionId: string | null
  /** True when a question is armed for chat — the composer shows a "Reply" affordance. */
  chatArmed: boolean
  /** `message` (deny only): the operator's note to the agent — a plan card's comment. */
  onDecision: (permId: string, decision: 'allow' | 'deny' | 'always', message?: string) => void
  /** Dry-run a standing-rule pattern for a pending card. The server owns matching, risk and copy. */
  onPreviewRule: (permId: string, pattern: string, scope: RuleScope) => Promise<RulePreview>
  /** Grant a standing rule from a pending card. Resolves the card locally on success; rejects with
   *  the `ApiRequestError` otherwise (branch on `apiErrorCode`) and leaves the card pending. */
  onGrantRule: (permId: string, pattern: string, scope: RuleScope, confirm: boolean) => Promise<GrantResult>
  onAnswer: (questionId: string, selected: string[], mode?: 'option' | 'freeform' | 'chat') => void
  /** Set/clear the chat-armed question (toggles off if the same id is passed again). */
  onChat: (questionId: string) => void
  onPrompt: (text: string, attachmentIds: AttachmentIds, context?: PromptContext, replySource?: 'suggested') => void
  /** `onPrompt` minus chat-arming: always a prompt frame through the same send/queue path
   *  (busy = queued server-side, closed socket = held here), never a question's answer.
   *  For text the user did not type into the composer (the Changes tab's review).
   *  Returns the send stage: `'sent'` or `'buffered'`. */
  onPlainPrompt: (text: string, attachmentIds: AttachmentIds, context?: PromptContext) => PromptSendResult
  /** Fire while the user is typing/steering (before send) — refreshes autopilot's human-deference window. */
  onActivity: () => void
  onInterrupt: () => void
  /** Stop the live turn and run this prompt next ("interrupt and post"). Returns
   *  whether the frame was written — false means keep the draft (socket closed). */
  onInterruptAndPrompt: (text: string, attachmentIds: AttachmentIds, replySource?: 'suggested', context?: PromptContext) => boolean
  onSetMode: (mode: string) => void
  onCancelQueued: (index: number) => void
  /** Stop the live turn and run queued prompt `index` next (the queued card's Send now). */
  onSendQueuedNow: (index: number) => void
  commands: Command[]
  commandResult: CommandResultView | null
  onCommand: (name: string, args: string) => void
  /** Switch model: 'now' stops + restarts a busy turn on the new model; 'after_turn'
   *  hands the model to the SDK without interrupting (applies on the next turn).
   *  `effort` (engines with the `reasoningEffort` capability) rides the same switch;
   *  omitted, the session's effort is left as it is. */
  onSetModel: (id: string, when: 'now' | 'after_turn', effort?: string) => void
  dismissCommandResult: () => void
  /** Close the error banner. The inline transcript card keeps the durable record. */
  dismissError: () => void
  /** Fetch and prepend the previous window of older turns (lazy scrollback). */
  onLoadOlder: () => void
}

/**
 * @param channel which WebSocket channel to attach on. 'route' (the default) is the
 *   page's socket; the AI drawer passes 'assistant' so its attach never displaces
 *   the session the page has open.
 */
export function useSessionRuntime(
  sessionId: string,
  initialPrompt?: string,
  channel: SocketChannel = 'route',
): SessionRuntime {
  const {
    attach,
    detach,
    on,
    off,
    connectionState,
    prompt,
    sendInterrupt,
    interruptAndPrompt,
    permissionResponse,
    answerQuestion,
    setPermissionMode,
    cancelQueued,
    sendQueuedNow,
    command,
    activity,
  } = useSessionSocket(channel)

  const [state, dispatch] = useReducer(transcriptReducer, initialTranscript)

  // Double-buffer: during a gap-heal/reconnect the reducer clears `turns`/`subAgents`
  // and rebuilds them from the replay, but keeps the previously-rendered content in
  // `staleTurns`/`staleSubAgents`. Route ALL view-facing transcript reads through the
  // visible selectors at this single point, then hand the components a `state` whose
  // `turns`/`subAgents` already reflect the double-buffer — so no component needs to
  // know the heal is happening (no blank-then-rebuild flash). Outside a heal this is a
  // no-op: the selectors return the live arrays and `viewState === state`.
  const visibleTurns = selectVisibleTurns(state)
  const visibleSubAgents = selectVisibleSubAgents(state)
  const viewState: TranscriptState = useMemo(
    () =>
      visibleTurns === state.turns && visibleSubAgents === state.subAgents
        ? state
        : { ...state, turns: visibleTurns, subAgents: visibleSubAgents },
    [state, visibleTurns, visibleSubAgents],
  )

  // Asks held across a replay (reducer `heldAsks`) are released once the server has
  // had time to re-send them: a held ask that never comes back was resolved or
  // withdrawn while this view was away. The clock starts when the replay settles, so
  // a slow replay cannot run it out before the re-send could even arrive.
  useEffect(() => {
    if (state.heldAsks.length === 0 || state.replaying) return
    const t = setTimeout(() => dispatch({ type: '_releaseHeldAsks' }), HELD_ASK_GRACE_MS)
    return () => clearTimeout(t)
  }, [state.heldAsks, state.replaying])
  // What the pinned ask panels show — held asks included — so the shortcuts and the
  // chat-arming below agree with them instead of flickering off mid-heal.
  const askTurns = useMemo(() => selectAskTurns(viewState.turns, viewState.heldAsks), [viewState.turns, viewState.heldAsks])

  const qc = useQueryClient()
  const { data: sessions } = useSessions()
  const sessionRecord = sessions?.find((s) => s.id === sessionId)
  const waitsForModeAcknowledgement = sessionRecord?.engine !== 'claude_code'
  const [modeState, setModeState] = useState<{ sessionId: string; mode: string } | null>(null)
  const mode = modeState?.sessionId === sessionId ? modeState.mode : 'interactive'
  const [modeRequest, setModeRequest] = useState<{ sessionId: string; mode: string } | null>(null)
  const pendingMode = modeRequest?.sessionId === sessionId ? modeRequest.mode : null
  const [armedQuestionId, setArmedQuestionId] = useState<string | null>(null)
  // Live ack-watchdog timers (one per send), cleared on unmount so a closed session
  // never dispatches into an unmounted reducer.
  const ackTimersRef = useRef<Set<ReturnType<typeof setTimeout>>>(new Set())
  useEffect(() => {
    const timers = ackTimersRef.current
    return () => { for (const t of timers) clearTimeout(t); timers.clear() }
  }, [])
  const [commands, setCommands] = useState<Command[]>([])
  const [commandResult, setCommandResult] = useState<CommandResultView | null>(null)
  const modeRef = useRef('interactive')

  // Attach / detach + subscribe to session events
  useEffect(() => {
    // The session-scope rule for frames whose `sessionId` is OPTIONAL: a frame tagged
    // for a different session is dropped, an untagged one passes through. Untagged
    // means connection-level (or a legacy server) — there is no other view it could
    // belong to, so applying it here is the only sane reading. One helper for THIS
    // hook's handlers, not one copy per handler: the predicate has to mean the same
    // thing for every optional-id frame reaching this view's reducer, and it previously
    // drifted (`error` frames were not scoped at all). It is deliberately not shared
    // with ws/liveBatch.ts's same-shaped check — that one is socket-level (against the
    // socket's `activeSessionId`, and a no-op while that is null), a different scope
    // with a different null rule, so merging them would broaden one of the two.
    // Handlers below whose frame type REQUIRES a sessionId keep the strict `!==` form.
    const isForOtherSession = (frameSessionId: string | undefined): boolean =>
      Boolean(frameSessionId) && frameSessionId !== sessionId

    const onEvent = (e: SessionEvent) => {
      // Replay frames (replayReset, replay content, replayComplete) are stamped
      // server-side with their owning sessionId, just like live events. A stale replay
      // for a session the user has navigated away from must not reach this reducer —
      // its replayReset would wipe this session's transcript to empty (the
      // blank-on-navigation bug).
      if (isForOtherSession((e as { sessionId?: string }).sessionId)) return
      // Native mode changes may be deferred or refused. A received request is not
      // proof of application; metadata (or the attach status snapshot) is the ack.
      if ((e.type === 'sessionMeta' || e.type === 'status') && e.permissionMode) {
        setModeState({ sessionId, mode: e.permissionMode })
        setModeRequest((request) => request?.sessionId === sessionId && (
          request.mode === e.permissionMode || (request.mode === 'default' && e.permissionMode !== 'plan')
        ) ? null : request)
      }
      if (e.type === 'error' && (
        e.code === 'codex_permission_mode_refused' || e.code === 'codex_sandbox_change_refused'
      )) setModeRequest(null)
      dispatch(e)
    }
    const onRotated = (msg: WsRotatedMsg) => {
      if (msg.sessionId !== sessionId) return
      // Route into the reducer so the rotation is anchored into the transcript
      // timeline (the single source of ordering) and scrolls with history.
      dispatch({ type: '_rotation', from: msg.fromAccount, to: msg.toAccount, reason: msg.reason })
    }
    // I3 — surface direct `error` frames (SESSION_NOT_FOUND, frame_too_large, etc.)
    const onError = (msg: WsErrorMsg) => {
      // Session-scoped errors must not land on whichever session happens to be open:
      // an async failure from another session carries that session's id and would
      // otherwise paint this view's error banner.
      if (isForOtherSession(msg.sessionId)) return
      dispatch({
        type: 'error', code: msg.code, message: msg.message, resetsAt: msg.resetsAt ?? null,
        questionId: msg.questionId, permId: msg.permId,
      })
    }

    // The edge's positive receipt for a prompt frame (server/bridge/ws.py). This is the
    // frame that closes the "did it even reach the server?" gap: the first one arrives
    // BEFORE the session wake-up, so it lands in milliseconds even when the turn itself
    // is two minutes away.
    const onPromptAck = (msg: WsPromptAckMsg) => {
      if (msg.sessionId !== sessionId) return
      dispatch({ type: '_promptStage', stage: msg.stage })
    }
    // The server refused the prompt and the socket re-queued it for the next flush —
    // the bubble goes back to "held", not to an error: the prompt is still coming.
    const onPromptHeld = (msg: WsPromptRejectedMsg) => {
      if (msg.sessionId !== sessionId) return
      dispatch({ type: '_promptHeld', text: msg.text })
    }

    const onCommands = (msg: { sessionId: string; commands: Command[] }) => {
      if (msg.sessionId !== sessionId) return
      setCommands(msg.commands)
    }
    const onCommandResult = (msg: { sessionId: string; ok: boolean; render?: string; data?: unknown; error?: string }) => {
      if (msg.sessionId !== sessionId) return
      // A refusal that explains itself (D-16a: an app command from automation, or one
      // sent with more text) carries its own notice — show the server's words as-is.
      const noticeText = msg.render === 'notice' ? (msg.data as { text?: unknown } | undefined)?.text : undefined
      if (!msg.ok && typeof noticeText === 'string' && noticeText) { dispatch({ type: '_notice', text: noticeText }); return }
      if (!msg.ok) { dispatch({ type: '_notice', text: msg.error ? `Command failed: ${msg.error}` : 'Command failed' }); return }
      if (msg.render === 'clear')  { dispatch({ type: '_clear', text: (msg.data as { text: string })?.text ?? 'Conversation cleared' }); return }
      if (msg.render === 'notice') { dispatch({ type: '_notice', text: (msg.data as { text: string })?.text ?? '' }); return }
      if (msg.render === 'help' || msg.render === 'context' || msg.render === 'mcp') { setCommandResult({ render: msg.render, data: msg.data }) }
    }

    on('sessionEvent', onEvent)
    on('rotated', onRotated)
    on('error', onError)
    on('commands', onCommands)
    on('commandResult', onCommandResult)
    on('promptAck', onPromptAck)
    on('promptHeld', onPromptHeld)
    // Seed the user's prompt optimistically so it shows the instant the session
    // opens, before the SDK echoes it back. The reducer adopts (re-keys) this
    // turn when the real `user` event arrives, so there's no duplicate. The seed
    // is idempotent, so React StrictMode's double-effect is harmless. One-shot at
    // mount: `initialPrompt` is intentionally excluded from the dep array below.
    if (initialPrompt) dispatch({ type: '_seedUserPrompt', text: initialPrompt })
    attach(sessionId)

    return () => {
      off('sessionEvent', onEvent)
      off('rotated', onRotated)
      off('error', onError)
      off('commands', onCommands)
      off('commandResult', onCommandResult)
      off('promptAck', onPromptAck)
      off('promptHeld', onPromptHeld)
      detach(sessionId)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId])

  // Decision handler for permission cards. Only resolve the card OPTIMISTICALLY when
  // the frame actually left the browser: on a closed socket the send is rejected
  // (permissionResponse returns false and emits NOT_CONNECTED, surfaced as a banner),
  // so we must keep the card interactive rather than falsely marking it resolved (#505).
  const onDecision = useCallback(
    (permId: string, decision: 'allow' | 'deny' | 'always', message?: string) => {
      if (permissionResponse(sessionId, permId, decision, ...(message === undefined ? [] : [message]))) {
        // Carry the decision so the reducer leaves a record where the card was.
        dispatch({ type: '_resolvePermission', permId, decision })
        // A session-wide 'always' can mint a standing rule server-side; refresh the lists.
        if (decision === 'always') void qc.invalidateQueries({ queryKey: ['permission-rules'] })
      }
    },
    [sessionId, permissionResponse, qc],
  )

  const onPreviewRule = useCallback(
    (permId: string, pattern: string, scope: RuleScope) =>
      api.post<RulePreview>('/permission-rules/preview', { sessionId, permId, pattern, scope }),
    [sessionId],
  )

  // The server resolves the card and the WS `permissionResolved` echo follows; the reducer is
  // idempotent on permId, so the local clear here only makes the card vanish without waiting.
  const onGrantRule = useCallback(
    async (permId: string, pattern: string, scope: RuleScope, confirm: boolean) => {
      const res = await api.post<GrantResult>(
        `/sessions/${sessionId}/permissions/${permId}/always`, { pattern, scope, confirm },
      )
      dispatch({ type: '_resolvePermission', permId, decision: 'always' })
      // Sibling cards the new rule swept: clear them now, without a decision (no duplicate notice).
      for (const id of res.resolvedPermIds) {
        if (id !== permId) dispatch({ type: '_resolvePermission', permId: id })
      }
      void qc.invalidateQueries({ queryKey: ['permission-rules'] })
      return res
    },
    [sessionId, qc],
  )

  // Answer handler for question cards. Send an answer over WS; on a confirmed
  // send, resolve the question locally and carry the chosen labels on the card.
  // Returns whether the frame actually went out.
  //
  // On the LIVE path the server delivers the answer as a tool result and never
  // echoes it, so the local resolution is the only record of it. The ORPHANED
  // path (a restart killed the waiter — see server/sessions/orphaned_asks.py) is
  // the exception: there is no future left to resolve, so the server delivers the
  // selection as the next turn's PROMPT, which does echo back as a user bubble.
  const deliverAnswer = useCallback(
    (questionId: string, selected: string[], mode: 'option' | 'freeform' | 'chat') => {
      const sent = answerQuestion(sessionId, questionId, selected, mode)
      if (!sent) return false
      // Resolve in place — the answered question card stays anchored where it was asked,
      // carrying the chosen labels. (Previously this also appended a user bubble at the
      // transcript tail; the agent's continuation rendered above it, leaving the answer
      // stranded at the bottom. The inline resolution is the single source of truth now.)
      dispatch({ type: '_resolveQuestion', questionId, selected })
      // If this question was armed for chat, the answer resolves it — disarm.
      setArmedQuestionId((cur) => (cur === questionId ? null : cur))
      return true
    },
    [sessionId, answerQuestion],
  )

  const onAnswer = useCallback(
    (questionId: string, selected: string[], mode: 'option' | 'freeform' | 'chat' = 'option') => {
      if (deliverAnswer(questionId, selected, mode)) {
        // A confirmed send supersedes any prior "answer not sent" banner from a
        // failed attempt on this question — clear it (only that banner, never an
        // unrelated error already on screen).
        if (state.error?.code === 'answer_not_sent') dispatch({ type: '_clearError' })
        return
      }
      // Socket wasn't open — REJECT, don't buffer. A buffered answer replayed after
      // reconnect is UNSAFE: the server's QuestionRegistry._reconcile resolves a stale
      // answer onto whatever single question is pending NOW, so a late replay can answer
      // the WRONG question with old content (#505). Keep the card interactive so the user
      // can retry once connected, and surface the not-sent error.
      dispatch({
        type: 'error',
        code: 'answer_not_sent',
        message: "Not connected — your answer wasn't sent. Reconnect and try again.",
      })
    },
    [deliverAnswer, state.error],
  )

  // Toggle "armed for chat" for a question: the next composer send becomes its answer.
  const onChat = useCallback(
    (questionId: string) => {
      setArmedQuestionId((cur) => (cur === questionId ? null : questionId))
    },
    [],
  )

  // The prompt send itself — shared by onPrompt (after its chat-arming branch) and
  // onPlainPrompt, so the two can never take different send/queue paths.
  const sendPrompt = useCallback(
    (text: string, attachmentIds: AttachmentIds, context?: PromptContext, replySource?: 'suggested'): PromptSendResult => {
      // Send FIRST, then record — the frame's fate is what the bubble reports, and a
      // prompt the socket had to hold must not be drawn as one that is on its way.
      // (Omit the trailing arg entirely when there's no context, rather than passing an
      // explicit `undefined` — callers, and their test mocks, that assert the prompt was
      // sent with exactly 3 args must keep seeing exactly 3.)
      const result = replySource
        ? prompt(sessionId, text, attachmentIds, context, replySource)
        : context
        ? prompt(sessionId, text, attachmentIds, context)
        : prompt(sessionId, text, attachmentIds)
      // Track the sent prompt so a reconnect whose replayReset outruns the
      // transcript-file write can re-assert it instead of dropping it silently — and
      // render it immediately as a pending bubble carrying that stage.
      dispatch({ type: '_trackSentPrompt', text, stage: result })
      // Ack watchdog. Fires unconditionally after every send; the reducer decides
      // whether anything is actually still unacknowledged by then, so there is no
      // per-prompt timer bookkeeping to get wrong. Cleared on unmount.
      const timer = setTimeout(() => {
        ackTimersRef.current.delete(timer)
        dispatch({ type: '_promptStalled' })
      }, PROMPT_ACK_TIMEOUT_MS)
      ackTimersRef.current.add(timer)
      return result
    },
    [sessionId, prompt],
  )
  // Composer handlers — when a question is armed for chat, the next message answers
  // that question (mode='chat') and unblocks the turn; otherwise it's a normal prompt.
  // (Chat replies go through the answer channel, which carries no attachments.)
  const onPrompt = useCallback(
    (text: string, attachmentIds: AttachmentIds, context?: PromptContext, replySource?: 'suggested') => {
      if (armedQuestionId) {
        // A chat reply is delivered through the answer channel — route it through the
        // same gated path as onAnswer so a closed socket REJECTS (visible error, card
        // kept interactive) instead of falsely resolving the question (#505).
        onAnswer(armedQuestionId, [text], 'chat')
        return
      }
      sendPrompt(text, attachmentIds, context, replySource)
    },
    [sendPrompt, onAnswer, armedQuestionId],
  )
  const onPlainPrompt = useCallback(
    (text: string, attachmentIds: AttachmentIds, context?: PromptContext) => sendPrompt(text, attachmentIds, context),
    [sendPrompt],
  )
  const onInterrupt = useCallback(
    () => {
      setArmedQuestionId(null)
      sendInterrupt(sessionId)
    },
    [sessionId, sendInterrupt],
  )
  // "Interrupt and post": stop the live turn and run this text next. The server's
  // interrupt denies any parked question, so this is always a fresh prompt (never a
  // chat reply) — disarm locally to match. Returns whether the frame left the browser
  // so the composer can keep the draft on a closed socket (#505 rule for controls).
  const onInterruptAndPrompt = useCallback(
    (text: string, attachmentIds: AttachmentIds, replySource?: 'suggested', context?: PromptContext): boolean => {
      setArmedQuestionId(null)
      // Trailing args only when set, as `sendPrompt` does (callers assert exact arity).
      const sent = context ? interruptAndPrompt(sessionId, text, attachmentIds, replySource, context)
        : replySource ? interruptAndPrompt(sessionId, text, attachmentIds, replySource)
        : interruptAndPrompt(sessionId, text, attachmentIds)
      if (sent) dispatch({ type: '_trackSentPrompt', text })
      return sent
    },
    [sessionId, interruptAndPrompt],
  )
  const onSetMode = useCallback(
    (m: string) => {
      // Codex acknowledges only the effective mode, including deferred changes and
      // plan exit's restored mode. Legacy engines retain their existing send ack.
      if (!setPermissionMode(sessionId, m)) return
      if (waitsForModeAcknowledgement) {
        setModeRequest({ sessionId, mode: m })
      } else {
        setModeState({ sessionId, mode: m })
      }
    },
    [sessionId, setPermissionMode, waitsForModeAcknowledgement],
  )
  const onCancelQueued = useCallback(
    (index: number) => cancelQueued(sessionId, index),
    [sessionId, cancelQueued],
  )
  const onSendQueuedNow = useCallback(
    (index: number) => {
      // The server's interrupt denies any parked question, so disarm chat to match.
      // Not `_trackSentPrompt`: the prompt was tracked when it was first sent.
      if (sendQueuedNow(sessionId, index)) setArmedQuestionId(null)
    },
    [sessionId, sendQueuedNow],
  )
  const onCommand = useCallback((name: string, args: string) => command(sessionId, name, args), [sessionId, command])
  const onActivity = useCallback(() => { activity?.(sessionId) }, [sessionId, activity])
  const dismissCommandResult = useCallback(() => setCommandResult(null), [])
  const dismissError = useCallback(() => dispatch({ type: '_clearError' }), [])

  // Keep modeRef current so external keydown handlers can read the latest mode.
  useEffect(() => {
    modeRef.current = mode
  }, [mode])

  // Determine if any open permission/question block exists. Read the VISIBLE turns
  // (via viewState) so these action affordances stay in step with what's on screen
  // during a heal, rather than flickering off while the replay rebuilds `turns`.
  const hasOpenAction = askTurns.some((t) =>
    t.blocks.some((b) => b.kind === 'permission' || b.kind === 'question'),
  )

  // If the armed question is no longer LIVE (resolved/replaced), disarm. A resolved
  // question stays inline as an answered block (live:false), so presence alone is not
  // enough — e.g. the server's questionResolved frame (answered from another tab, or
  // re-resolved after a mid-turn reattach) resolves the block without this client's
  // deliverAnswer ever disarming.
  //
  // Scans only `viewState.turns` (the main thread), never a sub-agent's mirrored copy
  // in `state.subAgents[pid].turns` — deliberately: the reducer's `question` case
  // always appends the block to the main thread first and mirrors it into the
  // sub-thread second (reducer.ts `mirrorCard`), and `questionResolved` walks every
  // sub-thread to resolve both copies together (see `resolveQuestionInPlace`). A
  // question can therefore never be live in a sub-thread while its main-thread copy
  // is resolved, so the main copy alone is always sufficient to decide disarm.
  useEffect(() => {
    if (!armedQuestionId) return
    const stillOpen = askTurns.some((t) =>
      t.blocks.some((b) => b.kind === 'question' && b.questionId === armedQuestionId && b.live),
    )
    // eslint-disable-next-line react-hooks/set-state-in-effect -- disarm in sync with transcript changes
    if (!stillOpen) setArmedQuestionId(null)
  }, [askTurns, armedQuestionId])

  // ── Status-strip derived data ──────────────────────────────────────────────
  // Account: the session record's account, overridden by the latest rotation.
  const { data: accounts } = useAccounts()
  const { data: appSettings } = useSettings()
  // The view mode is keyed by session id (like `modeState` above), so opening a
  // different session reads as Normal without an effect. The epoch is not reset:
  // it only has to differ from the last value a mounted block saw.
  const [viewModeState, setViewModeState] = useState<{ sessionId: string; mode: TranscriptViewMode; epoch: number }>(
    { sessionId, mode: 'normal', epoch: 0 },
  )
  const viewMode: TranscriptViewMode = viewModeState.sessionId === sessionId ? viewModeState.mode : 'normal'
  const changeViewMode = useCallback((next: (current: TranscriptViewMode) => TranscriptViewMode) => {
    setViewModeState((v) => {
      const current = v.sessionId === sessionId ? v.mode : 'normal'
      const mode = next(current)
      return mode === current ? v : { sessionId, mode, epoch: v.epoch + 1 }
    })
  }, [sessionId])
  const setViewMode = useCallback((m: TranscriptViewMode) => changeViewMode(() => m), [changeViewMode])
  const cycleViewMode = useCallback(() => changeViewMode(nextViewMode), [changeViewMode])
  const { toolDetailMode, thinkingCollapsed } = resolveViewMode(viewMode, {
    defaultToolDetail: appSettings?.defaultToolDetail ?? 'auto',
    thinkingCollapsed: appSettings?.thinkingCollapsed ?? true,
  })

  // Re-attach when this session leaves a PRE-SPAWN state (`pending_approval` /
  // `queued`) while the view is open. The mount-time attach above ran BEFORE the
  // driver existed, so the bridge took its read-only detached path; the server
  // defers the initial prompt "until the first WS attach" and only a LIVE attach
  // pops + sends it. Without a fresh attach the prompt is orphaned: a Fable session
  // approved from its own view sat empty, and the titler named it after the CLI's
  // `/model` bookkeeping (2026-09-02). Keyed on the record's status — the approve
  // mutation invalidates the sessions query, and the poll covers approvals (or a
  // freed queue slot) that happen elsewhere. The ref carries the session id so a
  // route change can't pair the old session's status with the new one's.
  const recordStatus = sessionRecord?.status
  const prevStatusRef = useRef<{ id: string; status: string | undefined }>({ id: sessionId, status: undefined })
  useEffect(() => {
    const prev = prevStatusRef.current
    prevStatusRef.current = { id: sessionId, status: recordStatus }
    if (prev.id !== sessionId || prev.status === undefined || recordStatus === undefined) return
    if (isPreSpawnStatus(prev.status) && !isPreSpawnStatus(recordStatus)) attach(sessionId)
  }, [sessionId, recordStatus, attach])

  // Header title: prefer the session's name (the AI-generated/auto title, the
  // same value shown on the dashboard card) so the two stay consistent. Fall
  // back to a live transcript `title` event, then the sessionId prefix.
  const title = sessionRecord?.name ?? state.title ?? sessionId.slice(0, 8)
  // The reckoned goal autopilot drives toward, shown beside the title in the
  // header (SessionGoalText hides it when it's just the title fallback).
  const goal = sessionRecord?.effectiveGoal ?? null
  const goalSource = sessionRecord?.goalSource ?? null
  const latestRotation =
    state.rotations.length > 0 ? state.rotations[state.rotations.length - 1].to : null
  const account = latestRotation ?? sessionRecord?.accountName ?? '—'

  // Model: the record's chosen alias (same source the dashboard card shows), with the
  // optimistic pick layered on top until the record catches up. `state.model` is the
  // SDK's producing model and is exposed separately as `liveModel` — binding the picker
  // to it is what made every session look pinned to the account default.
  const recordModel = sessionRecord?.model ?? null
  // Optimistic model pick: the picker shows the requested alias the moment it is
  // chosen instead of waiting for the 5s sessions poll (a lagging picker reads as
  // "snapped back", the very bug this replaces). `seen` is the record's model at pick
  // time; the override retires as soon as the record moves off it (caught up, or
  // changed elsewhere — either way the record is fresher).
  const [modelOverride, setModelOverride] = useState<{ model: string | null; seen: string | null } | null>(null)
  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect -- retire the override once the record moves
    if (modelOverride && recordModel !== modelOverride.seen) setModelOverride(null)
  }, [recordModel, modelOverride])
  const onSetModel = useCallback((id: string, when: 'now' | 'after_turn', effort?: string) => {
    const model = id === 'default' ? null : id
    setModelOverride((cur) => ({ model, seen: cur ? cur.seen : recordModel }))
    if (effort === undefined) {
      command(sessionId, 'model', when === 'after_turn' ? `${id} --after-turn` : id)
      return
    }
    // The `/model` slash command has no effort slot; the HTTP route is the same
    // `session_actions.set_model` path with one, and takes the same `when`.
    api.post(`/sessions/${sessionId}/model`, { model, effort, when })
      .then(() => qc.invalidateQueries({ queryKey: QK.sessions }))
      .catch((err: unknown) => {
        setModelOverride(null)
        dispatch({
          type: 'error',
          code: apiErrorCode(err) ?? 'effort_not_set',
          message: apiErrorDetail(err).message ?? `Couldn't set reasoning effort to ${effort}.`,
        })
      })
  }, [sessionId, command, recordModel, qc])
  const model = modelOverride ? modelOverride.model : recordModel
  const modelPending = sessionRecord?.modelPending ?? false
  const liveModel = state.model

  const accountUsage = accounts?.find((a) => a.name === account)?.usage ?? null
  const accountWindows = usageWindows(accountUsage)
  const quota = accountWindows.length > 0 ? accountWindows : null

  // Prefer the SDK's exact context occupancy (the `/context` data) when a live turn
  // has reported it; fall back to the per-call usage approximation for historic or
  // not-yet-run sessions. The approximation must NOT use `usage.input + cacheRead`
  // from a live ResultMessage — that is a per-turn aggregate that reads 0%.
  const contextPct = remainingFromContextUsage(state.contextUsage)
    ?? remainingContextPct(state.usage, state.model)
  // Sub-agent chips derive from the visible turns so they hold steady through a heal.
  const subAgents = selectSubAgents(viewState.turns, viewState.subAgents)
  const recordBackgroundWork = sessionRecord?.backgroundWork
  const backgroundWork = useMemo(
    () => selectBackgroundWork(viewState.turns, viewState.backgroundTasks, recordBackgroundWork),
    [viewState.turns, viewState.backgroundTasks, recordBackgroundWork],
  )

  // See the interface doc: live event first, record cache second, one place.
  const suggestions = state.latestSuggestions.length > 0
    ? state.latestSuggestions
    : sessionRecord?.latestSuggestions ?? []

  // Re-send attach to recover from a stuck load (the SessionPlaceholder Retry).
  const reattach = useCallback(() => attach(sessionId), [attach, sessionId])

  // A rewind (D-9) this view cannot show — undone, or cutting a turn it does not hold —
  // replays: a fresh attach full-replays the server's chain, and the reducer
  // double-buffers it. Once per `replayFor` value, so a re-delivered event cannot loop.
  useEffect(() => { if (state.replayFor) attach(sessionId) }, [state.replayFor, attach, sessionId])
  const dismissRewind = useCallback((rewindId: string) => dispatch({ type: '_rewindExpired', rewindId }), [])

  // Lazy scrollback: fetch and prepend the previous window of older turns.
  const loadingOlderRef = useRef(false)
  const onLoadOlder = useCallback(() => {
    if (loadingOlderRef.current) return
    if (state.earliestTurn <= 0) return     // already at session start
    loadingOlderRef.current = true
    dispatch({ type: '_setLoadingOlder', value: true })
    fetchOlderTurns(sessionId, state.earliestTurn)
      .then((res) => {
        dispatch({ type: '_prependHistory', events: res.events, earliestTurn: res.earliestTurn })
      })
      .catch(() => {
        dispatch({ type: '_setLoadingOlder', value: false })
      })
      .finally(() => { loadingOlderRef.current = false })
  }, [sessionId, state.earliestTurn])

  return {
    sessionId,
    state: viewState,
    mode,
    pendingMode,
    toolDetailMode,
    thinkingCollapsed,
    viewMode,
    setViewMode,
    cycleViewMode,
    viewModeEpoch: viewModeState.epoch,
    connectionState,
    reattach,
    dismissRewind,
    title,
    goal,
    goalSource,
    account,
    model,
    modelPending,
    liveModel,
    quota,
    contextPct,
    memoryFiles: state.memoryFiles,
    suggestions,
    subAgents,
    backgroundWork,
    hasOpenAction,
    armedQuestionId,
    chatArmed: armedQuestionId !== null,
    onDecision,
    onPreviewRule,
    onGrantRule,
    onAnswer,
    onChat,
    onPrompt,
    onPlainPrompt,
    onActivity,
    onInterrupt,
    onInterruptAndPrompt,
    onSetMode,
    onCancelQueued,
    onSendQueuedNow,
    commands,
    commandResult,
    onCommand,
    onSetModel,
    dismissCommandResult,
    dismissError,
    onLoadOlder,
  }
}
