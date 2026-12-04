/**
 * J3 / J4 + SC 4.1.3 — what a screen reader hears from a working session (#1416).
 *
 * `SessionAriaLive` is the session's one output live region. The journey asks:
 * "New output is announced once, not per token and not twice" (J3) and "The
 * hand-back is announced" (J4). The events go through the REAL transcript
 * reducer, so `openBlockId` and `turns` identity change exactly as they do in a
 * live session, and the hand-off label comes from the same `summaryOutcome`
 * SessionBody uses.
 */
import { describe, it, expect, afterEach } from 'vitest'
import { render } from '@testing-library/react'
import { useEffect, useRef } from 'react'
import { SessionAriaLive, type HandOffNotice } from '@/features/sessions/SessionAriaLive'
import { initialTranscript, transcriptReducer, type TranscriptState, type Turn } from '@/session/reducer'
import type { SessionEvent } from '@/session/events'
import { summaryOutcome } from '@/session/turnSummary'
import { announcements, settle, startReader, virtual } from './sr'

afterEach(async () => { await virtual.stop() })

/** A session view driven by real events: apply each, re-render, let the reader hear it. */
async function liveSession() {
  let state: TranscriptState = initialTranscript
  let handOff: HandOffNotice | null = null
  const view = () => (
    <SessionAriaLive turns={state.turns} replaying={state.replaying} openBlockId={state.openBlockId} handOff={handOff} />
  )
  const { rerender } = render(view())
  await startReader()
  return {
    async emit(...events: SessionEvent[]) {
      for (const ev of events) {
        state = transcriptReducer(state, ev)
        rerender(view())
        await settle()
      }
    },
    /** A re-render with nothing new — e.g. a poll or a sibling's state change. */
    async rerenderUnchanged() {
      state = { ...state, turns: [...state.turns] }
      rerender(view())
      await settle()
    },
    async handBack(status: string, reason: string, busy = false) {
      const o = summaryOutcome(status, reason, null, busy)
      handOff = o?.reason ? { label: o.label, reason: o.reason } : null
      rerender(view())
      await settle()
    },
  }
}

const stream = (turnId: string, ...chunks: string[]): SessionEvent[] =>
  chunks.map((text) => ({ type: 'textDelta', turnId, text }))

describe('J3 — new output is announced once', () => {
  it('a streamed reply is spoken once, when it finishes — not per token', async () => {
    const s = await liveSession()
    await s.emit({ type: 'replayComplete' })
    expect(await announcements()).toEqual(['polite: History loaded'])

    await s.emit({ type: 'turnStart', turnId: 't1' }, ...stream('t1', 'The', ' fix', ' is in.'))
    // Mid-stream: nothing new has been said.
    expect(await announcements()).toEqual(['polite: History loaded'])

    await s.emit({ type: 'turnEnd', turnId: 't1' })
    expect(await announcements()).toEqual(['polite: History loaded', 'polite: The fix is in.'])
  })

  it('is not repeated by later re-renders, tool activity or the turn ending', async () => {
    const s = await liveSession()
    await s.emit({ type: 'replayComplete' }, { type: 'turnStart', turnId: 't1' }, ...stream('t1', 'Running ', 'the tests.'))
    // A tool call closes the text block: that is when it is read.
    await s.emit({
      type: 'toolCall', turnId: 't1', toolId: 'tool-1', name: 'Bash', toolKind: 'bash', input: { command: 'pytest' },
    })
    await s.emit({ type: 'toolResult', toolId: 'tool-1', ok: true, payload: {} })
    await s.rerenderUnchanged()
    await s.emit({ type: 'turnEnd', turnId: 't1' })
    await s.rerenderUnchanged()
    const said = (await announcements()).filter((a) => a.includes('Running the tests.'))
    expect(said).toEqual(['polite: Running the tests.'])
  })

  it('history replayed on attach is not read out — only "History loaded"', async () => {
    const s = await liveSession()
    await s.emit({ type: 'turnStart', turnId: 'old' }, ...stream('old', 'Old answer.'), { type: 'turnEnd', turnId: 'old' })
    await s.emit({ type: 'replayComplete' })
    await s.rerenderUnchanged()
    expect(await announcements()).toEqual(['polite: History loaded'])
  })
})

describe('J4 — the hand-back is announced', () => {
  it('a hand-back reason is spoken once with its label, and not again on re-render', async () => {
    const s = await liveSession()
    await s.emit({ type: 'replayComplete' })
    await s.handBack('handed_back', 'Which branch should I target?')
    await s.rerenderUnchanged()
    const said = (await announcements()).filter((a) => a.includes('Which branch'))
    expect(said).toHaveLength(1)
    expect(said[0]).toMatch(/^polite: .+ — Which branch should I target\?$/)
  })

  it('a mid-turn question is spoken as "Asked you — <reason>"', async () => {
    const s = await liveSession()
    await s.emit({ type: 'replayComplete' })
    await s.handBack('working', 'Need the API key name', true)
    expect(await announcements()).toContain('polite: Asked you — Need the API key name')
  })
})

/**
 * Seeded defect: the component as it was before #1416 — the live region rewritten
 * with the latest text on EVERY render. The same "once" assertion must fail on it,
 * or the tests above prove nothing about the reader.
 */
function NaiveMirror({ turns }: { turns: Turn[] }) {
  const ref = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const t = [...turns].reverse().find((x) => x.role === 'assistant')
    const b = t && [...t.blocks].reverse().find((x) => x.kind === 'text')
    if (ref.current && b?.kind === 'text') ref.current.textContent = b.text
  }, [turns])
  return <div ref={ref} aria-live="polite" />
}

describe('J3 — negative controls', () => {
  it('a per-render mirror speaks every token and repeats itself', async () => {
    let state: TranscriptState = { ...initialTranscript, replaying: false }
    const { rerender } = render(<NaiveMirror turns={state.turns} />)
    await startReader()
    for (const ev of [{ type: 'turnStart', turnId: 't1' } as SessionEvent, ...stream('t1', 'The', ' fix'), { type: 'turnEnd', turnId: 't1' } as SessionEvent]) {
      state = transcriptReducer(state, ev)
      rerender(<NaiveMirror turns={state.turns} />)
      await settle()
    }
    rerender(<NaiveMirror turns={[...state.turns]} />)
    await settle()
    const said = await announcements()
    // A partial token is spoken, and the finished text more than once.
    expect(said).toContain('polite: The')
    expect(said.filter((a) => a === 'polite: The fix').length).toBeGreaterThan(1)
  })

  it('the same text written into a region with no aria-live is never announced', async () => {
    const { rerender } = render(<div data-testid="quiet" />)
    await startReader()
    rerender(<div data-testid="quiet">The fix is in.</div>)
    await settle()
    expect(await announcements()).toEqual([])
  })
})
