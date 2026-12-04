/**
 * SessionAriaLive — sr-only aria-live region that mirrors the latest assistant
 * text for screen readers. Owns its own ref + effect (the region is an external
 * system; text is written imperatively, so there's no setState and no extra
 * render). Suppressed while replaying; announces "History loaded" once on
 * replayComplete.
 *
 * Output is announced ONCE per text block, when the block closes (it is no longer
 * `openBlockId` — a tool call, the next block or `turnEnd` closed it), never per
 * streamed delta and never again on a re-render that leaves it unchanged. Writing
 * the growing text on every delta made a reader speak "The", "The fix", "The fix
 * is in"… and re-speak it whenever `turns` changed identity (#1416, J3). A hand-off — the mid-turn "Asked you" or a "Handed back" —
 * is announced once, as "<label> — <reason>", whenever that pair changes; never
 * on mount (the post-turn summary card in the transcript is a virtualized row,
 * which would re-announce on every remount, so the announcement lives here).
 *
 * Kept as a standalone component so the session runtime doesn't have to expose a
 * ref (which would make every runtime field access read as a ref during render).
 */

import { useEffect, useRef } from 'react'
import type { Turn } from '@/session/reducer'

/** A hand-off to announce: the summary card's label and the session's reason. */
export interface HandOffNotice {
  label: string
  reason: string
}

/** The last assistant text block, and whether it is still streaming. */
function latestOutput(turns: Turn[], openBlockId: string | null) {
  const lastAssistantTurn = [...turns].reverse().find((t) => t.role === 'assistant')
  const block = lastAssistantTurn && [...lastAssistantTurn.blocks].reverse().find((b) => b.kind === 'text')
  if (!block || block.kind !== 'text') return null
  // Keyed on id AND text: a closed block's text no longer changes, but a block id
  // can be reused for different text (a re-delivered turn), which is new output.
  return { key: `${block.id}\n${block.text}`, text: block.text, open: block.id === openBlockId }
}

export function SessionAriaLive({ turns, replaying, openBlockId, handOff = null }: {
  turns: Turn[]
  replaying: boolean
  /** `SessionState.openBlockId` — the block still receiving deltas. Not announced until it closes. */
  openBlockId: string | null
  handOff?: HandOffNotice | null
}) {
  const liveRef = useRef<HTMLDivElement>(null)
  const prevReplayingRef = useRef(true)
  // The output block last announced (or already on screen when history loaded).
  const announcedOutputRef = useRef<string | null>(null)
  const handOffText = handOff ? `${handOff.label} — ${handOff.reason}` : null
  // The pair as it stood at mount: what the session already said is not news.
  const announcedRef = useRef(handOffText)

  useEffect(() => {
    const el = liveRef.current
    if (!el) return
    if (replaying) {
      prevReplayingRef.current = true
      return
    }
    const output = latestOutput(turns, openBlockId)
    if (prevReplayingRef.current) {
      prevReplayingRef.current = false
      // What history already holds is not news.
      announcedOutputRef.current = output?.key ?? null
      el.textContent = 'History loaded'
      return
    }
    if (!output || output.open || output.key === announcedOutputRef.current) return
    announcedOutputRef.current = output.key
    // Mirror last ~200 chars (enough for a screen reader without flooding)
    el.textContent = output.text.slice(-200)
  }, [turns, replaying, openBlockId])

  // After the output effect, so a hand-off that changes in the same commit as the
  // turns is the line that is read.
  useEffect(() => {
    const el = liveRef.current
    if (!el || handOffText === announcedRef.current) return
    announcedRef.current = handOffText
    if (handOffText) el.textContent = handOffText
  }, [handOffText])

  return (
    <div
      ref={liveRef}
      aria-live="polite"
      aria-atomic="false"
      aria-label="Session output"
      className="sr-only"
    />
  )
}
