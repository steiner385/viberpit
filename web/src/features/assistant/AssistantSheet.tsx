/**
 * AssistantSheet — the AI drawer's live content: header, starter chips, transcript
 * and composer, wired to the assistant's own session (never the page's).
 *
 * State machine, in order:
 *   1. `status` loading            → skeleton.
 *   2. assistant not enabled       → a placeholder pointing at Settings.
 *   3. enabled, no session yet     → auto-creates one on mount; a create error shows
 *      a retry button instead of spinning forever.
 *   4. a session id exists         → mount a SECOND SessionRuntimeProvider (its own
 *      WebSocket channel — see `ws/client.ts`'s `SocketChannel` — so attaching the
 *      assistant thread never displaces whatever session the page has open) and
 *      render the real drawer body.
 *
 * The body is a separate child component (`AssistantSheetBody`) rather than inline
 * here so it can call `useSessionRuntimeContext()` — the provider's own descendant,
 * not the component that renders the provider.
 */
import { useCallback, useEffect, useState } from 'react'
import { useLocation } from 'react-router-dom'
import { useAssistantSession, useAssistantStatus } from '@/api/assistant'
import { SessionRuntimeProvider, useSessionRuntimeContext } from '@/features/sessions/SessionRuntimeProvider'
import {
  createSessionFailureMessage,
  describeCreateSessionFailure,
} from '@/features/sessions/createSessionFailure'
import { TranscriptView } from '@/features/sessions/transcript/TranscriptView'
import { SessionComposer } from '@/features/sessions/composer/SessionComposer'
import { useMentionSessions } from '@/features/sessions/composer/useMentionSessions'
import { SessionErrorBanner } from '@/features/sessions/panels/SessionErrorBanner'
import { PendingPermissionPanel } from '@/features/sessions/panels/PendingPermissionPanel'
import { PendingQuestionPanel } from '@/features/sessions/panels/PendingQuestionPanel'
import { useOpenSessionId } from '@/shell/openSessionId'
import { statusTier } from '@/session/statusTier'
import { Button } from '@/ui/Button'
import { AssistantHeader } from './AssistantHeader'
import { FollowUpChips, StarterChips } from './StarterChips'
import { startersFor } from './starters'
import { notify } from '@/shell/notify'
import { useAssistantGestures, usePendingAssistantSend } from '@/shell/assistantGestures'
import { selectPromptScope } from '@/session/selectors'
import type { PromptContext } from '@/session/events'
import { AssistantScope } from './AssistantScope'

export function AssistantSheet() {
  const status = useAssistantStatus()
  const create = useAssistantSession()

  // Auto-create the assistant's session the first time the drawer is opened while
  // enabled — there is no "start a session" affordance in this UI, unlike the
  // page's sessions, which the user explicitly starts from a prompt.
  useEffect(() => {
    if (status.data?.enabled && !status.data.sessionId && !create.isPending) {
      create.mutate({})
    }
    // Deliberately NOT depending on `create` (mutateAsync/isPending are a fresh
    // identity every render) — only re-fire when the facts that gate the create
    // actually change.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [status.data?.enabled, status.data?.sessionId])

  // A `/btw` question parked while the assistant is off is dropped, not kept for later:
  // sending it after a re-enable, out of the blue, is never what was asked.
  const { pendingSend, take } = usePendingAssistantSend()
  const disabled = status.data?.enabled === false
  useEffect(() => {
    if (disabled && pendingSend) take()
  }, [disabled, pendingSend, take])

  if (status.isLoading) return <AssistantSkeleton />
  if (!status.data?.enabled) return <AssistantDisabled />

  if (!status.data.sessionId) {
    return create.isError
      ? <AssistantCreateError error={create.error} onRetry={() => { create.mutate({}) }} />
      : <AssistantSkeleton />
  }

  const sessionId = status.data.sessionId
  return (
    <SessionRuntimeProvider key={sessionId} sessionId={sessionId} channel="assistant">
      <AssistantSheetBody />
    </SessionRuntimeProvider>
  )
}

function AssistantSheetBody() {
  const rt = useSessionRuntimeContext()
  const { pathname } = useLocation()
  const openSessionId = useOpenSessionId()
  // A NoticeCard's "Ask about it" prefills the composer rather than sending outright
  // (unlike a starter chip) — a fresh object on every ask, even for the same text
  // twice, so Composer's prefill effect re-fires (see Composer.tsx's externalDraft).
  const [draftSeed, setDraftSeed] = useState<{ text: string } | null>(null)

  // What every prompt from this drawer carries — composer, Send now, chips and a parked
  // `/btw` alike: the route, and the session the side chat is about (D-12). Read at
  // send time, never captured.
  const scopedContext = useCallback((sessionId: string | null): PromptContext => (
    { route: pathname, ...(sessionId ? { sessionId } : {}) }
  ), [pathname])
  const contextProvider = useCallback(() => scopedContext(openSessionId), [scopedContext, openSessionId])

  // `/btw <question>` (D-12): send the question `requestAssistant` parked, once the
  // replay has settled — about the session it was asked in, and only while that session
  // is still the open one; otherwise it is dropped with a notice rather than sent about
  // another. `onPlainPrompt` is the composer's send/queue path (a running turn queues
  // it) without chat-arming, so an armed question never swallows it as its answer.
  // `take()` clears the slot as it reads it, so a remount, a re-render or a second
  // effect run never sends it twice; a question parked before this session existed is
  // sent as soon as it does, because this body only mounts then.
  const { pendingSend, take } = usePendingAssistantSend()
  const settled = !rt.state.replaying
  const { onPlainPrompt } = rt
  useEffect(() => {
    if (!settled || !pendingSend) return
    const parked = take()
    if (parked === null) return
    if (parked.sessionId !== openSessionId) {
      notify.warning('That question was about another session — ask again here', { pill: true })
      return
    }
    onPlainPrompt(parked.text, [], scopedContext(parked.sessionId))
  }, [settled, pendingSend, take, onPlainPrompt, scopedContext, openSessionId])

  // `@` session mentions (spec v2 §10.2): only the assistant drawer's composer gets
  // this — a coding session's Composer never receives mentionSource at all.
  const mentionSource = useMentionSessions()

  // Publish this turn's liveness to `DrawerHost` so Escape can interrupt it before
  // closing the drawer, instead of abandoning an in-flight assistant turn silently.
  const turnLive = statusTier(rt.state.status.state) === 'busy'
  useAssistantGestures({ turnLive, interrupt: rt.onInterrupt })

  return (
    <div className="flex h-full min-h-0 flex-col">
      <AssistantHeader scope={
        <AssistantScope
          current={openSessionId}
          scope={selectPromptScope(rt.state.turns)}
          inFlight={turnLive || rt.state.queued.length > 0}
        />
      } />
      {/* Session-level errors (a failed wake, an unknown thread) used to reach this
          runtime's reducer and render nowhere — SessionBody was the only surface. */}
      <SessionErrorBanner rt={rt} />
      {/* NOT a scroller itself: TranscriptView's own scroll box is the one that sticks
          to the bottom and owns the Scroll-to-bottom button. This wrapper used to be
          `overflow-y-auto`, which let the transcript grow to full height inside it, so
          the outer div scrolled instead and new replies landed below the fold with no
          auto-follow and no button. The chips sit outside the transcript's scroller:
          starters only render on an empty thread, follow-ups under the last answer. */}
      <div className="flex min-h-0 flex-1 flex-col" aria-live="polite">
        <StarterChips starters={startersFor(pathname, openSessionId)} contextProvider={contextProvider} />
        <TranscriptView
          variant="assistant"
          turns={rt.state.turns}
          rotations={rt.state.rotations}
          model={rt.state.model}
          toolDetailMode={rt.toolDetailMode}
          thinkingCollapsed={rt.thinkingCollapsed}
          viewModeEpoch={rt.viewModeEpoch}
          // Only the live-open block streams as plain text; during replay the open
          // id is meaningless (mirrors SessionBody's TranscriptView call).
          streamingBlockId={rt.state.replaying ? null : rt.state.openBlockId}
          onAnswer={rt.onAnswer}
          subAgents={rt.state.subAgents}
          earliestTurn={rt.state.earliestTurn}
          loadingOlder={rt.state.loadingOlder}
          onLoadOlder={rt.onLoadOlder}
          onAsk={(text) => setDraftSeed({ text })}
          followSignal={rt.state.pendingSentSeq}
        />
        <FollowUpChips contextProvider={contextProvider} />
      </div>
      {/* Pinned permission / question panels, exactly as SessionBody mounts them. Turn
          filters open permissions and live questions OUT of the transcript on the
          assumption that these panels render them above the composer — an assumption
          the drawer did not honour until 2026-09-16, when the assistant's gated
          `dispatch_backlog` cards (DESTRUCTIVE → always a card, even in full-auto)
          were pended and re-emitted by the daemon but had no surface here, so the
          operator saw nothing and their next message steer-denied each one. The
          gate is unchanged; this only gives it somewhere to be answered. */}
      {/* "Always allow…" (#3527): the same standing-rule chooser a session page offers,
          as the drawer's two lifetimes. The rule is created by the operator's tap through
          the human-only rule routes — the assistant's token can reach none of them. */}
      <PendingPermissionPanel
        turns={rt.state.turns} held={rt.state.heldAsks}
        onDecision={rt.onDecision}
        hasRepo={false}
        onPreviewRule={rt.onPreviewRule}
        onGrantRule={rt.onGrantRule}
        assistant
      />
      <PendingQuestionPanel
        turns={rt.state.turns} held={rt.state.heldAsks}
        onAnswer={rt.onAnswer}
        onChat={rt.onChat}
        armedQuestionId={rt.armedQuestionId}
      />
      <SessionComposer
        rt={rt}
        hideSessionControls
        contextProvider={contextProvider}
        externalDraft={draftSeed}
        mentionSource={mentionSource}
      />
      <p className="border-t border-edge px-3 py-1 text-xs text-ink-muted">
        AI-generated. Actions ask for confirmation.
      </p>
    </div>
  )
}

function AssistantSkeleton() {
  return (
    <div className="flex h-full flex-col gap-3 p-4" aria-busy="true">
      <div className="h-4 w-1/3 animate-pulse rounded bg-surface-raised" />
      <div className="h-4 w-2/3 animate-pulse rounded bg-surface-raised" />
      <div className="h-4 w-1/2 animate-pulse rounded bg-surface-raised" />
    </div>
  )
}

function AssistantDisabled() {
  return (
    <div className="space-y-3 p-4 text-sm text-ink-muted">
      <p className="font-medium text-ink">The assistant isn&rsquo;t enabled.</p>
      <p>Enable it in Settings to start using the assistant.</p>
    </div>
  )
}

/**
 * Read through the shared create-session triage rather than `Error.message`: an
 * `ApiRequestError`'s message is the literal `API error <status>`, so a fleet
 * refusal showed the user "API error 500" and nothing else (#2184). The drawer
 * creates an ordinary session, so it gets the New Session dialog's reading of
 * the same failures for free.
 */
function AssistantCreateError({ error, onRetry }: { error: unknown; onRetry: () => void }) {
  const message = createSessionFailureMessage(describeCreateSessionFailure(error))
  return (
    <div className="space-y-3 p-4 text-sm">
      <p className="font-medium text-ink">Couldn&rsquo;t start the assistant</p>
      <p className="text-ink-muted">{message}</p>
      <Button type="button" variant="secondary" onClick={onRetry}>Retry</Button>
    </div>
  )
}
