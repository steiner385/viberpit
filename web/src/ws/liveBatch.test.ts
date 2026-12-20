// @vitest-environment node
// web/src/ws/liveBatch.test.ts
import { describe, it, expect } from 'vitest'
import { createGapState, resetSeq, resetGens, floorGen, handleLiveBatch, describeSrcSeqGap } from './liveBatch'
import type { SessionEvent } from '@/session/events'

const ev = (over: Record<string, unknown>): SessionEvent =>
  ({ type: 'textDelta', turnId: 't1', text: 'x', ...over }) as unknown as SessionEvent

describe('handleLiveBatch', () => {
  it('dispatches contiguous events for the active session with no heal', () => {
    const state = createGapState()
    const r = handleLiveBatch(
      [ev({ seq: 0, sessionId: 's1' }), ev({ seq: 1, sessionId: 's1' })],
      { activeSessionId: 's1', state },
    )
    expect(r.dispatch).toHaveLength(2)
    expect(r.needsHeal).toBe(false)
  })

  it('flags a heal when a seq is missing', () => {
    const state = createGapState()
    handleLiveBatch([ev({ seq: 0, sessionId: 's1' })], { activeSessionId: 's1', state })
    const r = handleLiveBatch([ev({ seq: 2, sessionId: 's1' })], { activeSessionId: 's1', state })
    expect(r.needsHeal).toBe(true)
  })

  it('drops events belonging to a non-active session', () => {
    const state = createGapState()
    const r = handleLiveBatch(
      [ev({ seq: 0, sessionId: 's2' })],
      { activeSessionId: 's1', state },
    )
    expect(r.dispatch).toHaveLength(0)
    expect(r.needsHeal).toBe(false)   // another session's gap must not heal ours
  })

  it('drops and does not track a tagged frame while no session is active (#2959)', () => {
    const state = createGapState()
    handleLiveBatch([ev({ seq: 3, srcSeq: 18, sessionId: 's1' })], { activeSessionId: 's1', state })
    // Navigated to a non-session page: a leaked/stray frame for s1 arrives.
    const r = handleLiveBatch(
      [ev({ seq: 0, srcSeq: 145, sessionId: 's1' })],
      { activeSessionId: null, state },
    )
    expect(r.dispatch).toHaveLength(0)
    expect(r.srcSeqGaps).toEqual([])
    expect(r.needsHeal).toBe(false)
    expect(state.lastSeq.get('s1')).toBe(3)
    expect(state.lastSrcSeq.get('s1')).toBe(18)
  })

  it('still dispatches an untagged frame while no session is active', () => {
    const state = createGapState()
    const r = handleLiveBatch([ev({})], { activeSessionId: null, state })
    expect(r.dispatch).toHaveLength(1)
  })

  it('re-baselines after resetSeq (reconnect replay) without a false gap', () => {
    const state = createGapState()
    handleLiveBatch([ev({ seq: 5, sessionId: 's1' })], { activeSessionId: 's1', state })
    resetSeq(state, 's1')
    const r = handleLiveBatch([ev({ seq: 0, sessionId: 's1' })], { activeSessionId: 's1', state })
    expect(r.needsHeal).toBe(false)
  })

  it('passes through untagged lifecycle events for the active session', () => {
    const state = createGapState()
    const replayReset = { type: 'replayReset', sessionId: 's1' } as unknown as SessionEvent
    const r = handleLiveBatch([replayReset], { activeSessionId: 's1', state })
    expect(r.dispatch).toEqual([replayReset])
    expect(r.needsHeal).toBe(false)
  })

  it('drops an exact duplicate frame (seq === prev) silently — no dispatch, no heal, lastSeq unchanged', () => {
    const state = createGapState()
    handleLiveBatch([ev({ seq: 0, sessionId: 's1' })], { activeSessionId: 's1', state })
    const r = handleLiveBatch([ev({ seq: 0, sessionId: 's1', text: 'retransmit' })], {
      activeSessionId: 's1',
      state,
    })
    expect(r.dispatch).toHaveLength(0)
    expect(r.needsHeal).toBe(false)
    expect(state.lastSeq.get('s1')).toBe(0)
  })

  it('drops a stale frame (seq < prev) and flags a heal — the stream is confused', () => {
    const state = createGapState()
    handleLiveBatch([ev({ seq: 5, sessionId: 's1' })], { activeSessionId: 's1', state })
    const r = handleLiveBatch([ev({ seq: 3, sessionId: 's1', text: 'stale' })], {
      activeSessionId: 's1',
      state,
    })
    expect(r.dispatch).toHaveLength(0)
    expect(r.needsHeal).toBe(true)
    expect(state.lastSeq.get('s1')).toBe(5)
  })

  it('still dispatches and heals a forward gap (existing behavior preserved)', () => {
    const state = createGapState()
    handleLiveBatch([ev({ seq: 0, sessionId: 's1' })], { activeSessionId: 's1', state })
    const r = handleLiveBatch([ev({ seq: 2, sessionId: 's1' })], { activeSessionId: 's1', state })
    expect(r.dispatch).toHaveLength(1)
    expect(r.needsHeal).toBe(true)
    expect(state.lastSeq.get('s1')).toBe(2)
  })

  it('applies a replayReset mid-batch in frame order (stale-straddle guard)', () => {
    // The server's single outbound FIFO can flush a stale old-epoch event and the
    // fresh replayReset in the SAME batch, stale FIRST (detach→attach while the
    // batcher held pre-detach frames). Processing must be single-pass in frame
    // order: the stale seq lands, THEN the reset clears the baseline — so the new
    // live epoch's seq 0 is accepted. A pre-scan reset (reset applied before the
    // batch is walked) lets the stale seq re-poison the fresh baseline → seq 0
    // registers a false gap → detach+attach heal loop mid-turn.
    const state = createGapState()
    const r1 = handleLiveBatch(
      [
        ev({ seq: 7, sessionId: 's1', text: 'stale straggler' }),
        { type: 'replayReset', sessionId: 's1' } as unknown as SessionEvent,
        ev({ sessionId: 's1', text: 'replayed history' }),
        { type: 'replayComplete', sessionId: 's1' } as unknown as SessionEvent,
      ],
      { activeSessionId: 's1', state },
    )
    expect(r1.needsHeal).toBe(false)
    const r2 = handleLiveBatch([ev({ seq: 0, sessionId: 's1' })], { activeSessionId: 's1', state })
    expect(r2.needsHeal).toBe(false)
  })

  it('an untagged replayReset re-baselines the active session', () => {
    // Legacy/edge frames may omit the sessionId tag; the reset then applies to
    // the session being viewed (same fallback the client always used).
    const state = createGapState()
    handleLiveBatch([ev({ seq: 5, sessionId: 's1' })], { activeSessionId: 's1', state })
    handleLiveBatch([{ type: 'replayReset' } as unknown as SessionEvent], { activeSessionId: 's1', state })
    const r = handleLiveBatch([ev({ seq: 0, sessionId: 's1' })], { activeSessionId: 's1', state })
    expect(r.needsHeal).toBe(false)
  })

  it('flags a heal when the FIRST post-reset frame arrives above seq 0 (leading loss)', () => {
    // The server restarts its per-attach seq at 0 and a GAP sentinel consumes a seq
    // precisely to leave a detectable hole — but a hole BEFORE the first delivered
    // frame was invisible against a deleted baseline (leading loss swallowed
    // silently; found by the cross-layer pipeline fuzz). replayReset now seeds the
    // baseline to -1 so seq 0 is contiguous and a first frame at seq>0 heals.
    const state = createGapState()
    handleLiveBatch([{ type: 'replayReset', sessionId: 's1' } as unknown as SessionEvent],
      { activeSessionId: 's1', state })
    const r = handleLiveBatch([ev({ seq: 2, sessionId: 's1' })], { activeSessionId: 's1', state })
    expect(r.needsHeal).toBe(true)
    expect(r.dispatch).toHaveLength(1) // the frame itself still renders; the heal back-fills
  })

  // --- srcSeq loss telemetry (audit W2.3): additive, never heals or drops ---

  it('records a srcSeq gap without healing, and still dispatches the frame', () => {
    const state = createGapState()
    handleLiveBatch([ev({ seq: 0, sessionId: 's1', srcSeq: 10 })], { activeSessionId: 's1', state })
    const r = handleLiveBatch([ev({ seq: 1, sessionId: 's1', srcSeq: 12 })], { activeSessionId: 's1', state })
    expect(r.srcSeqGaps).toEqual([{
      sessionId: 's1', prev: 10, got: 12, seq: 1, prevSeq: 0, type: 'textDelta', skipped: [],
    }])
    expect(r.needsHeal).toBe(false)   // srcSeq gap ALONE must not heal
    expect(r.dispatch).toHaveLength(1)   // frame is still delivered
  })

  it('treats srcSeqSkip as contiguous (edge-consumed commandsChanged, #3278)', () => {
    const state = createGapState()
    handleLiveBatch([ev({ seq: 0, sessionId: 's1', srcSeq: 10 })], { activeSessionId: 's1', state })
    const r = handleLiveBatch([ev({ seq: 1, sessionId: 's1', srcSeq: 12, srcSeqSkip: 1 })], { activeSessionId: 's1', state })
    expect(r.srcSeqGaps).toEqual([])
    expect(state.srcContiguous.get('s1')).not.toBe(false)
    const r2 = handleLiveBatch([ev({ seq: 2, sessionId: 's1', srcSeq: 14 })], { activeSessionId: 's1', state })
    expect(r2.srcSeqGaps).toHaveLength(1)   // without the stamp it is still a gap
  })

  it('names the frame a reused seq dropped in the gap record (two producers, #3094)', () => {
    // Two producers stamp the same per-attach seq: the second frame (seq 1, srcSeq 11) is
    // eaten by the seq === prev dedup, so the next frame opens a srcSeq hole with a
    // CONTIGUOUS seq (no heal). The gap record must name the dropped frame.
    const state = createGapState()
    handleLiveBatch([ev({ seq: 0, sessionId: 's1', srcSeq: 9 }), ev({ seq: 1, sessionId: 's1', srcSeq: 10 })],
      { activeSessionId: 's1', state })
    const r = handleLiveBatch(
      [ev({ seq: 1, sessionId: 's1', srcSeq: 11 }), ev({ seq: 2, sessionId: 's1', srcSeq: 12 })],
      { activeSessionId: 's1', state },
    )
    expect(r.needsHeal).toBe(false)
    expect(r.dispatch).toHaveLength(1)
    expect(r.unseenSrcDedups).toEqual([
      { reason: 'dedup', sessionId: 's1', type: 'textDelta', seq: 1, srcSeq: 11 },
    ])
    expect(r.srcSeqGaps).toEqual([{
      sessionId: 's1', prev: 10, got: 12, seq: 2, prevSeq: 1, type: 'textDelta',
      skipped: [{ reason: 'dedup', sessionId: 's1', type: 'textDelta', seq: 1, srcSeq: 11 }],
    }])
    expect(describeSrcSeqGap(r.srcSeqGaps[0])).toBe(
      'type=textDelta seq=2 prevSeq=1 skipped=[dedup:textDelta@seq1/src11]')
  })

  it('does not flag a true re-send (repeated srcSeq) as an unseen-src dedup', () => {
    const state = createGapState()
    handleLiveBatch([ev({ seq: 0, sessionId: 's1', srcSeq: 10 })], { activeSessionId: 's1', state })
    const r = handleLiveBatch([ev({ seq: 0, sessionId: 's1', srcSeq: 10 })], { activeSessionId: 's1', state })
    expect(r.unseenSrcDedups).toEqual([])
    expect(r.srcSeqGaps).toEqual([])
  })

  it('reports no srcSeq gap for contiguous srcSeq', () => {
    const state = createGapState()
    handleLiveBatch([ev({ seq: 0, sessionId: 's1', srcSeq: 10 })], { activeSessionId: 's1', state })
    const r = handleLiveBatch([ev({ seq: 1, sessionId: 's1', srcSeq: 11 })], { activeSessionId: 's1', state })
    expect(r.srcSeqGaps).toHaveLength(0)
  })

  it('resets the srcSeq baseline on replayReset (no false gap after a reconnect replay)', () => {
    const state = createGapState()
    handleLiveBatch([ev({ seq: 0, sessionId: 's1', srcSeq: 99 })], { activeSessionId: 's1', state })
    handleLiveBatch([{ type: 'replayReset', sessionId: 's1' } as unknown as SessionEvent], { activeSessionId: 's1', state })
    const r = handleLiveBatch([ev({ seq: 0, sessionId: 's1', srcSeq: 3 })], { activeSessionId: 's1', state })
    expect(r.srcSeqGaps).toHaveLength(0)   // baseline cleared → the new epoch's srcSeq re-baselines
  })

  it('drops a replayReset tagged for a non-active session (blank-on-navigation guard)', () => {
    // A stale replay for session s2 arriving after the user navigated to s1 must NOT
    // reach s1's reducer: its replayReset would wipe s1's transcript to empty. Now that
    // the server tags replay frames with their sessionId, handleLiveBatch drops it.
    const state = createGapState()
    const r = handleLiveBatch(
      [
        { type: 'replayReset', sessionId: 's2' } as unknown as SessionEvent,
        ev({ sessionId: 's2', text: 'stale history' }),
      ],
      { activeSessionId: 's1', state },
    )
    expect(r.dispatch).toHaveLength(0)
    expect(r.needsHeal).toBe(false)
  })
})

describe('handleLiveBatch attach generations (#3357)', () => {
  const run = (state: ReturnType<typeof createGapState>, events: SessionEvent[]) =>
    handleLiveBatch(events, { activeSessionId: 's1', state })

  it('a newer gen starting again at seq 0 is not deduped and opens no srcSeq gap', () => {
    // The incident shape: forwarder A sent seq0/src1199, then forwarder B sent seq0/src1200
    // and seq1/src1201. Without gen, B's seq0 was eaten as a duplicate.
    const state = createGapState()
    run(state, [ev({ type: 'questionResolved', seq: 0, sessionId: 's1', srcSeq: 1199, gen: 1 })])
    const r = run(state, [
      ev({ type: 'questionResolved', seq: 0, sessionId: 's1', srcSeq: 1200, gen: 2 }),
      ev({ type: 'status', seq: 1, sessionId: 's1', srcSeq: 1201, gen: 2 }),
    ])
    expect(r.dispatch).toHaveLength(2)
    expect(r.unseenSrcDedups).toEqual([])
    expect(r.srcSeqGaps).toEqual([])
    expect(r.needsHeal).toBe(false)
    expect(state.lastGen.get('s1')).toBe(2)
    expect(state.lastSrcSeq.get('s1')).toBe(1201)
  })

  it('keeps lastSrcSeq across a gen bump, so a real srcSeq hole is still reported', () => {
    const state = createGapState()
    run(state, [ev({ seq: 0, sessionId: 's1', srcSeq: 10, gen: 1 })])
    const r = run(state, [ev({ seq: 0, sessionId: 's1', srcSeq: 13, gen: 2 })])
    expect(r.dispatch).toHaveLength(1)
    expect(r.srcSeqGaps).toHaveLength(1)
    expect(describeSrcSeqGap(r.srcSeqGaps[0])).toBe('type=textDelta seq=0 prevSeq=-1 gen=2 skipped=[]')
  })

  it('drops a frame from an older gen as stale, without touching seq or srcSeq', () => {
    const state = createGapState()
    run(state, [ev({ seq: 0, sessionId: 's1', srcSeq: 20, gen: 2 })])
    const r = run(state, [
      ev({ seq: 5, sessionId: 's1', srcSeq: 30, gen: 1 }),
      ev({ seq: 1, sessionId: 's1', srcSeq: 21, gen: 2 }),
    ])
    expect(r.dispatch).toHaveLength(1)
    expect(r.needsHeal).toBe(false)
    expect(r.srcSeqGaps).toEqual([])
    expect(state.lastSeq.get('s1')).toBe(1)
    expect(state.lastSrcSeq.get('s1')).toBe(21)
  })

  it('names a stale frame in the next gap record', () => {
    const state = createGapState()
    run(state, [ev({ seq: 0, sessionId: 's1', srcSeq: 20, gen: 2 })])
    const r = run(state, [
      ev({ seq: 3, sessionId: 's1', srcSeq: 21, gen: 1 }),
      ev({ seq: 1, sessionId: 's1', srcSeq: 22, gen: 2 }),
    ])
    expect(describeSrcSeqGap(r.srcSeqGaps[0])).toBe(
      'type=textDelta seq=1 prevSeq=0 gen=2 skipped=[stale:textDelta@seq3/src21/g1]')
  })

  it('replayReset and resumeOk record their gen, so the forwarder that follows is not re-baselined again', () => {
    const state = createGapState()
    run(state, [{ type: 'replayReset', sessionId: 's1', gen: 3 } as unknown as SessionEvent])
    expect(state.lastGen.get('s1')).toBe(3)
    run(state, [{ type: 'resumeOk', sessionId: 's1', gen: 4 } as unknown as SessionEvent])
    expect(state.lastGen.get('s1')).toBe(4)
    const r = run(state, [
      ev({ seq: 0, sessionId: 's1', gen: 4 }),
      ev({ seq: 2, sessionId: 's1', gen: 4 }),
    ])
    expect(r.needsHeal).toBe(true)   // a seq hole inside one gen still heals
  })

  it('a frame with a newer gen but a leading seq hole still heals', () => {
    const state = createGapState()
    run(state, [ev({ seq: 7, sessionId: 's1', gen: 1 })])
    const r = run(state, [ev({ seq: 1, sessionId: 's1', gen: 2 })])
    expect(r.needsHeal).toBe(true)
  })

  it('frames with no gen behave exactly as before', () => {
    const state = createGapState()
    run(state, [ev({ seq: 0, sessionId: 's1', srcSeq: 9 }), ev({ seq: 1, sessionId: 's1', srcSeq: 10 })])
    const r = run(state, [ev({ seq: 1, sessionId: 's1', srcSeq: 11 })])
    expect(r.dispatch).toHaveLength(0)
    expect(r.unseenSrcDedups).toHaveLength(1)
    expect(state.lastGen.size).toBe(0)
  })

  it('resetGens lets a new server socket start again at gen 1', () => {
    const state = createGapState()
    run(state, [ev({ seq: 0, sessionId: 's1', gen: 5 })])
    resetGens(state)
    const r = run(state, [ev({ seq: 0, sessionId: 's1', gen: 1 })])
    expect(r.dispatch).toHaveLength(1)
    expect(state.lastGen.get('s1')).toBe(1)
  })
})

describe('handleLiveBatch gen floor on a public attach (#3810)', () => {
  const run = (state: ReturnType<typeof createGapState>, active: string | null, events: SessionEvent[]) =>
    handleLiveBatch(events, { activeSessionId: active, state })
  const live = (seq: number, gen?: number) =>
    ev({ seq, sessionId: 's1', srcSeq: 1000 + seq, ...(gen === undefined ? {} : { gen }) })

  it('drops the old forwarder tail after leave → return, then accepts the new gen', () => {
    const state = createGapState()
    run(state, 's1', Array.from({ length: 11 }, (_, i) => live(i, 105)))
    // The user leaves: frames still flowing under gen 105 are owner-skipped.
    const away = run(state, null, Array.from({ length: 10 }, (_, i) => live(11 + i, 105)))
    expect(away.dispatch).toHaveLength(0)
    // The user returns: attach() floors the gen before the new attach's reset arrives.
    floorGen(state, 's1')
    const tail = run(state, 's1', [live(21, 105)])
    expect(tail.dispatch).toHaveLength(0)
    expect(tail.srcSeqGaps).toEqual([])
    expect(tail.needsHeal).toBe(false)
    // The new attach's reset and frames are accepted.
    const fresh = run(state, 's1', [
      { type: 'replayReset', sessionId: 's1', gen: 106 } as unknown as SessionEvent,
      live(0, 106), live(1, 106),
    ])
    expect(fresh.dispatch).toHaveLength(3)
    expect(fresh.needsHeal).toBe(false)
  })

  it('floors above gens seen only through owner-skipped frames', () => {
    const state = createGapState()
    run(state, null, [live(30, 7)])
    floorGen(state, 's1')
    expect(state.minGen.get('s1')).toBe(8)
    expect(run(state, 's1', [live(31, 7)]).dispatch).toHaveLength(0)
  })

  it('resetGens clears the floor, so a new socket\'s gen 1 is accepted', () => {
    const state = createGapState()
    run(state, 's1', [live(0, 40)])
    floorGen(state, 's1')
    resetGens(state)
    const r = run(state, 's1', [live(0, 1)])
    expect(r.dispatch).toHaveLength(1)
    expect(r.needsHeal).toBe(false)
  })

  it('frames with no gen (older server) behave exactly as before', () => {
    const state = createGapState()
    run(state, 's1', [live(0)])
    floorGen(state, 's1')
    expect(state.minGen.has('s1')).toBe(false)
    const r = run(state, 's1', [live(1)])
    expect(r.dispatch).toHaveLength(1)
    expect(r.needsHeal).toBe(false)
  })

  it('names earlier batches\' owner skips in the gap ctx', () => {
    const state = createGapState()
    run(state, 's1', [live(0, 105)])
    run(state, null, [live(1, 105), live(2, 105)])
    run(state, null, [live(3, 105)])
    // No floor (e.g. a re-activation that bypassed attach()): the hole is reported, with its cause.
    const r = run(state, 's1', [live(4, 105)])
    expect(r.srcSeqGaps).toHaveLength(1)
    expect(describeSrcSeqGap(r.srcSeqGaps[0])).toBe(
      'type=textDelta seq=4 prevSeq=0 gen=105 skipped=[] ownerSkipped=3@g105')
  })

  it('a replayReset clears the owner-skip count', () => {
    const state = createGapState()
    run(state, null, [live(1, 3)])
    run(state, 's1', [{ type: 'replayReset', sessionId: 's1', gen: 4 } as unknown as SessionEvent])
    expect(state.ownerSkips.has('s1')).toBe(false)
  })
})
