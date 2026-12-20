// web/src/ws/liveBatch.ts
import type { SessionEvent } from '@/session/events'

/** Per-session live-sequence baselines for gap detection.
 *
 *  `lastSeq` is the per-attach seq that drives dedup + self-heal (the client's
 *  correctness key). `lastSrcSeq` is the daemon's end-to-end SOURCE seq (`srcSeq`,
 *  audit W2.3): DIAGNOSTIC for heal (a hole never drops a frame), but it is ALSO the
 *  wave-3 catch-up cursor — the anchor a heal/reconnect re-attach sends as
 *  `sinceSrcSeq` so the server resumes from the daemon ring instead of full-replaying.
 *  `srcContiguous` gates that: true iff NO srcSeq hole has been observed since the last
 *  replayComplete/resumeOk (established on those, reset on replayReset, cleared on a
 *  hole). A cursor is only safe to send when the source stream has been unbroken. */
export interface GapState {
  lastSeq: Map<string, number>
  lastSrcSeq: Map<string, number>
  srcContiguous: Map<string, boolean>
  /** The daemon epoch that minted the current `lastSrcSeq` cursor (#497), taken from the
   *  `epoch` field on the resumeOk/replayComplete that established it. Sent back as
   *  `sinceEpoch` alongside `sinceSrcSeq` so the server can reject a cursor from a previous
   *  daemon epoch (a restart resets the srcSeq space to 0) and force a full replay. Absent
   *  ⇒ no epoch known ⇒ server full-replays (conservative). Pairs with `lastSrcSeq`. */
  srcEpoch: Map<string, string>
  /** The server attach generation (`gen`, #3357) whose seq space `lastSeq` belongs to.
   *  Each server forwarder restarts `seq` at 0, so a bare `seq` cannot tell two
   *  forwarders apart: a newer `gen` re-baselines `lastSeq`, an older one is stale.
   *  Per server socket — cleared on (re)connect by `resetGens`. */
  lastGen: Map<string, number>
  /** The lowest attach generation a public `attach()` will still accept for a session
   *  (#3810). Set by `floorGen` above every gen this socket has shown for that session, so
   *  the OLD forwarder's tail — still in flight while the detach/attach queue on the server —
   *  is dropped as `stale` instead of being taken for the current seq space. Per server
   *  socket — cleared by `resetGens`. */
  minGen: Map<string, number>
  /** Frames the ownership filter dropped for a session since its last replayReset/resumeOk,
   *  and the highest gen they carried (#3810). Telemetry for the gap log, and the gens it
   *  records also raise `floorGen`'s floor. Per server socket — cleared by `resetGens`. */
  ownerSkips: Map<string, OwnerSkips>
}

/** See `GapState.ownerSkips`. */
export interface OwnerSkips { count: number; gen?: number }

export function createGapState(): GapState {
  return {
    lastSeq: new Map(), lastSrcSeq: new Map(), srcContiguous: new Map(),
    srcEpoch: new Map(), lastGen: new Map(), minGen: new Map(), ownerSkips: new Map(),
  }
}

/** Forget every session's attach generation — call when a NEW server socket opens: its
 *  generation counter starts again at 1, so the old socket's values would make every new
 *  frame look stale (#3357). */
export function resetGens(state: GapState): void {
  state.lastGen.clear()
  state.minGen.clear()
  state.ownerSkips.clear()
}

/** Floor a session's attach generation on a public `attach()` (#3810). The server mints a
 *  new gen for every attach before it emits anything, and its counter only rises on one
 *  socket, so the new attach's gen is above every gen this socket has shown for the session
 *  — counting gens the ownership filter dropped while the view was away. Any frame below
 *  the floor is the previous forwarder's tail and is dropped as `stale`. No gen seen ⇒ no
 *  floor (an older server sends none). */
export function floorGen(state: GapState, sessionId: string): void {
  const seen = [state.lastGen.get(sessionId), state.ownerSkips.get(sessionId)?.gen]
    .filter((g): g is number => typeof g === 'number')
  if (seen.length === 0) return
  const floor = Math.max(...seen) + 1
  const prev = state.minGen.get(sessionId)
  if (prev === undefined || floor > prev) state.minGen.set(sessionId, floor)
}

/** Reset the per-attach + source-seq BASELINES for a session — called on replayReset
 *  and resumeOk so the next live event re-baselines instead of registering a false gap
 *  (applies to the source-seq telemetry too, so a reconnect replay / ring resume doesn't
 *  emit a spurious srcSeq gap). Deliberately does NOT touch `srcContiguous`: that flag is
 *  managed at each protocol site (replayReset clears it, replayComplete/resumeOk set it)
 *  because the two events want opposite contiguity outcomes from the same baseline reset.
 *
 *  The per-attach baseline is SEEDED to -1, not deleted: the server restarts its
 *  per-attach seq at 0 on every attach (full replay and ring resume alike), and a GAP
 *  sentinel consumes a seq precisely so the client sees a hole — but a hole BEFORE the
 *  first delivered frame is invisible against a deleted (undefined) baseline, silently
 *  swallowing leading loss (found by the cross-layer pipeline fuzz). Against -1, seq 0
 *  is contiguous and a first frame at seq>0 correctly flags a heal. */
export function resetSeq(state: GapState, sessionId: string): void {
  state.lastSeq.set(sessionId, -1)
  state.lastSrcSeq.delete(sessionId)
  // srcEpoch pairs with lastSrcSeq (it is that cursor's minting epoch), so clear it on the
  // same baseline reset (#497). The resumeOk/replayComplete that drives the reset re-sets it
  // from its own `epoch` field immediately after, so the current epoch is never lost.
  state.srcEpoch.delete(sessionId)
}

/** Invalidate the catch-up cursor for a session on a FRESH user-initiated attach.
 *  A public `attach(sessionId)` represents a brand-new view whose reducer mounts EMPTY
 *  (`key={sessionId}` remounts the runtime). The srcSeq cursor lives in the socket
 *  singleton and survives that remount, so a surviving `lastSrcSeq`/`srcContiguous` for
 *  this session is now STALE — a reopen re-attach that sent it as `sinceSrcSeq` would get
 *  `resumeOk` + the ring tail only against an empty transcript (nav-return tail-only bug).
 *  Clearing both forces `catchUpCursor` → null → the server full-replays from the durable
 *  transcript. Per-session by construction (Map deletes keyed on `sessionId`), so other
 *  sessions' cursors are untouched. Distinct from `resetSeq`: this DOES clear
 *  `srcContiguous` (the whole point — forbid catch-up), where a mid-stream reset must not. */
export function invalidateCatchUp(state: GapState, sessionId: string): void {
  state.lastSrcSeq.delete(sessionId)
  state.srcContiguous.delete(sessionId)
  // Drop the cursor's minting epoch too (#497) — a stale epoch would otherwise be sent as
  // sinceEpoch on the reopen re-attach; clearing it forces the full-replay default.
  state.srcEpoch.delete(sessionId)
}

/** The srcSeq cursor to send as `sinceSrcSeq` on a heal / reconnect re-attach, or null
 *  when a full replay is required. Returns `lastSrcSeq` ONLY when the source stream has
 *  stayed contiguous since the last replayComplete/resumeOk (no observed srcSeq hole) AND
 *  a lastSrcSeq exists. Any observed loss (or a not-yet-established baseline) → null → the
 *  client omits the cursor and the server full-replays from the durable transcript. */
export function catchUpCursor(state: GapState, sessionId: string): number | null {
  if (state.srcContiguous.get(sessionId) !== true) return null
  const last = state.lastSrcSeq.get(sessionId)
  return typeof last === 'number' ? last : null
}

/** The daemon epoch that minted the current catch-up cursor (#497), to send as `sinceEpoch`
 *  alongside `sinceSrcSeq`. Null when unknown — no `epoch` was carried on the frame that
 *  established the cursor (e.g. local/in-process mode), in which case the server rejects the
 *  cursor and full-replays. Only meaningful together with a non-null `catchUpCursor`. */
export function catchUpEpoch(state: GapState, sessionId: string): string | null {
  const e = state.srcEpoch.get(sessionId)
  return typeof e === 'string' ? e : null
}

/** A tagged frame `handleLiveBatch` filtered out instead of dispatching: `dedup` = its
 *  per-attach `seq` was not above the last applied one, `owner` = it belongs to a session
 *  other than the active one, `stale` = it came from an older attach generation than the
 *  one already applied (#3357). Carried for telemetry only (#3094). */
export interface SkippedFrame {
  reason: 'dedup' | 'owner' | 'stale'
  sessionId: string
  type?: string
  seq?: number
  srcSeq?: number
  gen?: number
}

/** A non-contiguous daemon source seq observed on the live stream — pure telemetry
 *  (audit W2.3), surfaced for the caller to log; it never affects dispatch/heal.
 *  `seq`/`prevSeq`/`type` describe the frame AT the hole (prevSeq = the per-attach seq
 *  applied before it), and `skipped` lists the tagged frames this same batch filtered out
 *  before the hole — so the log can name a frame lost to the filters (#3094). */
export interface SrcSeqGap {
  sessionId: string
  prev: number
  got: number
  seq?: number
  prevSeq?: number
  type?: string
  gen?: number
  skipped: SkippedFrame[]
  /** Owner-filter drops for this session since its last reset (#3810) — unlike `skipped`,
   *  this spans batches, so a hole left by an earlier batch's drops still names its cause. */
  ownerSkipped?: OwnerSkips
}

/** Cap on `SrcSeqGap.skipped`, which rides a log line. */
export const MAX_SKIPPED_IN_GAP = 5

// `seq` is the per-attach dedup/heal key; `srcSeq` is the daemon's additive
// end-to-end source seq (loss telemetry only — see GapState).
export interface WireMeta { seq?: number; sessionId?: string; srcSeq?: number; srcSeqSkip?: number; epoch?: string; gen?: number }
// `gen`: the server attach generation naming this frame's seq space (#3357).
// `srcSeqSkip`: source seqs the edge consumed (never forwarded) just before this frame.

/**
 * Filter a live batch to the active session and detect a sequence gap.
 *
 * Events without a `seq` (replay content, lifecycle frames) are always dispatched
 * and never affect gap tracking. Events tagged with a `sessionId` other than the
 * active one — or tagged at all while none is active — are dropped (a single
 * socket can interleave multiple sessions).
 *
 * Wire fields: `seq` is the per-attach dedup/heal key (restarts at 0 each attach).
 * `srcSeq` (optional, remote mode only — audit W2.3) is the daemon's end-to-end
 * SOURCE seq that survives re-attach; a hole in it is returned in `srcSeqGaps` as
 * pure loss telemetry and NEVER sets `needsHeal` or drops a frame.
 *
 * Idempotency contract for frames carrying both `seq` and `sessionId`: a frame
 * whose `seq` is not strictly greater than the last-applied seq for that session
 * (a duplicate or stale retransmit, e.g. after a reconnect) is dropped here and
 * never reaches `dispatch` — the reducer may assume at-most-once delivery of
 * tagged frames and never needs to de-duplicate. An exact re-send (`seq === prev`)
 * needs no heal (dropping it is the fix); a regression (`seq < prev`) means the
 * stream itself is confused, so it still flags `needsHeal`.
 *
 * A `replayReset` re-baselines its session's seq — applied HERE, in frame order,
 * not via a caller pre-scan: the server's single outbound FIFO can flush a stale
 * old-epoch event and the fresh replayReset in the SAME batch, stale FIRST
 * (detach→attach while the batcher held pre-detach frames — the stale-straddle
 * shape). Single-pass processing lets the stale seq land and THEN be wiped by
 * the reset, so the new epoch's seq 0 is accepted; a pre-scan reset would let
 * the stale seq re-poison the fresh baseline → false gap → heal loop mid-turn.
 * (The FIFO also guarantees stale frames precede the reset, so the duplicate-drop
 * rule above never eats a fresh post-reset frame.)
 *
 * Attach generation (`gen`, #3357): each server forwarder stamps its own `gen`, and its
 * `seq` restarts at 0. A frame whose `gen` is newer than the session's `lastGen` starts a
 * new seq space — `lastSeq` re-baselines to -1 (as `resetSeq` does) but `lastSrcSeq` is
 * KEPT, because the daemon's srcSeq runs on across attaches. A frame with an older `gen`
 * is a stale producer and is dropped (`stale`). Frames with no `gen` (an older server)
 * behave exactly as before.
 */
export function handleLiveBatch(
  events: SessionEvent[],
  ctx: { activeSessionId: string | null; state: GapState },
): {
  dispatch: SessionEvent[]
  needsHeal: boolean
  srcSeqGaps: SrcSeqGap[]
  unseenSrcDedups: SkippedFrame[]
} {
  const { activeSessionId, state } = ctx
  const dispatch: SessionEvent[] = []
  const srcSeqGaps: SrcSeqGap[] = []
  // Frames the `seq === prev` dedup dropped although their srcSeq was never seen: two
  // producers stamping one session's per-attach seq (#3094). Telemetry only.
  const unseenSrcDedups: SkippedFrame[] = []
  const skipped: SkippedFrame[] = []
  const noteSkip = (f: SkippedFrame): void => {
    if (skipped.length < MAX_SKIPPED_IN_GAP) skipped.push(f)
  }
  let needsHeal = false

  for (const e of events) {
    const meta = e as SessionEvent & WireMeta
    const etype = (e as { type?: string }).type
    // Re-baseline on replayReset BEFORE the ownership filter so a reset tagged
    // for a non-viewed session still clears THAT session's stale baseline
    // (falling back to the active session for legacy untagged frames).
    if (etype === 'replayReset') {
      const sid = meta.sessionId ?? activeSessionId
      if (sid) {
        resetSeq(state, sid)
        noteGen(state, sid, meta.gen)
        state.ownerSkips.delete(sid)
        // A full replay is starting: the source stream is NOT contiguous until it
        // finishes (replayComplete re-establishes the cursor baseline).
        state.srcContiguous.set(sid, false)
      }
    }
    // resumeOk (wave-3 cursor catch-up): the server resumed the live stream from our
    // srcSeq cursor instead of full-replaying. Re-baseline the per-attach + srcSeq
    // trackers (the ring tail restarts the per-attach seq at 0) and mark the source
    // contiguous — the transcript simply CONTINUES, so it is NOT dispatched to the
    // reducer (no replayReset, no stale-buffer cycle, no transcript-state change).
    if (etype === 'resumeOk') {
      const sid = meta.sessionId ?? activeSessionId
      if (sid) {
        resetSeq(state, sid)
        noteGen(state, sid, meta.gen)
        state.ownerSkips.delete(sid)
        state.srcContiguous.set(sid, true)
        // Re-anchor the cursor's epoch to the one the server resumed us under (#497). The
        // resetSeq above cleared it; set it fresh (or leave cleared when no epoch is carried
        // — an old server / local mode — so the next cursor is sent without a stale epoch).
        if (typeof meta.epoch === 'string') state.srcEpoch.set(sid, meta.epoch)
      }
      continue
    }
    // replayComplete ends a full replay: from here the source stream is a clean
    // baseline, so a future heal/reconnect may catch up from its cursor. (Still
    // dispatched below — the reducer needs it to clear `replaying`.)
    if (etype === 'replayComplete') {
      const sid = meta.sessionId ?? activeSessionId
      if (sid) {
        state.srcContiguous.set(sid, true)
        // Remember the epoch this fresh baseline was minted under (#497) so a later
        // heal/reconnect echoes it as sinceEpoch. Absent (local mode / old server) ⇒ clear
        // it, so the cursor is sent without an epoch and the server full-replays.
        if (typeof meta.epoch === 'string') state.srcEpoch.set(sid, meta.epoch)
        else state.srcEpoch.delete(sid)
      }
    }
    // Drop events explicitly owned by a different session — including when NO
    // session is active (a non-session page, or between detach and the next
    // attach): nothing views them, and tracking them would record that session's
    // sampled frames as srcSeq gaps against a stale baseline (#2959). Legacy
    // untagged frames still fall through to the active view.
    if (meta.sessionId && meta.sessionId !== activeSessionId) {
      noteSkip({
        reason: 'owner', sessionId: meta.sessionId, type: etype, seq: meta.seq,
        srcSeq: meta.srcSeq, gen: meta.gen,
      })
      noteOwnerSkip(state, meta.sessionId, meta.gen)
      continue
    }

    if (typeof meta.gen === 'number' && meta.sessionId) {
      const lastGen = state.lastGen.get(meta.sessionId)
      const minGen = state.minGen.get(meta.sessionId)
      if ((lastGen !== undefined && meta.gen < lastGen)
          || (minGen !== undefined && meta.gen < minGen)) {
        // An older forwarder's frame: its seq belongs to a space this session has left —
        // older than one already applied, or than the floor a public attach set (#3810).
        noteSkip({
          reason: 'stale', sessionId: meta.sessionId, type: etype, seq: meta.seq,
          srcSeq: meta.srcSeq, gen: meta.gen,
        })
        continue
      }
      if (lastGen === undefined || meta.gen > lastGen) {
        // A new seq space starts here. Keep lastSrcSeq: the daemon srcSeq is continuous.
        state.lastGen.set(meta.sessionId, meta.gen)
        if (typeof meta.seq === 'number') state.lastSeq.set(meta.sessionId, -1)
      }
    }

    const prevSeq = meta.sessionId ? state.lastSeq.get(meta.sessionId) : undefined
    if (typeof meta.seq === 'number' && meta.sessionId) {
      if (prevSeq !== undefined && meta.seq <= prevSeq) {
        // Duplicate or stale retransmit — drop it. A regression (seq < prev)
        // means the stream is confused and still needs a heal; an exact
        // re-send (seq === prev) is a harmless duplicate, handled silently.
        if (meta.seq < prevSeq) needsHeal = true
        const skip: SkippedFrame = {
          reason: 'dedup', sessionId: meta.sessionId, type: etype, seq: meta.seq, srcSeq: meta.srcSeq,
          gen: meta.gen,
        }
        noteSkip(skip)
        // A true re-send repeats a srcSeq already applied; one AHEAD of the last applied
        // srcSeq is a different frame wearing a reused seq — the "two producers" shape.
        const lastSrc = state.lastSrcSeq.get(meta.sessionId)
        if (meta.seq === prevSeq && typeof meta.srcSeq === 'number'
            && lastSrc !== undefined && meta.srcSeq > lastSrc) {
          unseenSrcDedups.push(skip)
        }
        continue
      }
      if (prevSeq !== undefined && meta.seq !== prevSeq + 1) needsHeal = true
      state.lastSeq.set(meta.sessionId, meta.seq)
    }

    // srcSeq loss telemetry (audit W2.3) — purely ADDITIVE: a non-contiguous daemon
    // source seq is recorded for the caller to log, but NEVER sets needsHeal or drops
    // the frame. Runs only for frames that pass the dedup above (a duplicate/stale
    // retransmit already `continue`d), so a retransmit can't register a false gap.
    if (typeof meta.srcSeq === 'number' && meta.sessionId) {
      const prevSrc = state.lastSrcSeq.get(meta.sessionId)
      if (prevSrc !== undefined && meta.srcSeq !== prevSrc + 1 + (meta.srcSeqSkip ?? 0)) {
        srcSeqGaps.push({
          sessionId: meta.sessionId, prev: prevSrc, got: meta.srcSeq,
          seq: meta.seq, prevSeq, type: etype, gen: meta.gen, skipped: [...skipped],
          ...ownerSkippedFor(state, meta.sessionId),
        })
        // A source-seq hole means events were lost between daemon and browser: the
        // cursor is no longer trustworthy, so forbid catch-up until a full replay (or a
        // fresh resumeOk) re-establishes contiguity. This is the browser-side guard that
        // pairs with the server's ring_covers `since <= head` check.
        state.srcContiguous.set(meta.sessionId, false)
      }
      state.lastSrcSeq.set(meta.sessionId, meta.srcSeq)
    }
    dispatch.push(e)
  }

  return { dispatch, needsHeal, srcSeqGaps, unseenSrcDedups }
}

/** Record the attach generation a replayReset/resumeOk announces (#3357). Never moves
 *  backwards; an absent `gen` (older server) leaves the tracker alone. */
function noteGen(state: GapState, sessionId: string, gen: number | undefined): void {
  if (typeof gen !== 'number') return
  const last = state.lastGen.get(sessionId)
  if (last === undefined || gen > last) state.lastGen.set(sessionId, gen)
}

/** Count an owner-filter drop for a session and remember the highest gen it carried. */
function noteOwnerSkip(state: GapState, sessionId: string, gen: number | undefined): void {
  const cur = state.ownerSkips.get(sessionId) ?? { count: 0 }
  cur.count += 1
  if (typeof gen === 'number' && (cur.gen === undefined || gen > cur.gen)) cur.gen = gen
  state.ownerSkips.set(sessionId, cur)
}

function ownerSkippedFor(state: GapState, sessionId: string): { ownerSkipped?: OwnerSkips } {
  const o = state.ownerSkips.get(sessionId)
  return o ? { ownerSkipped: { ...o } } : {}
}

/** The quoted context tail of a `transcript.srcseq.gap` log line. Everything variable
 *  sits inside ONE quoted string so the error sink's normalizer folds it to `<str>` and
 *  the fingerprint stays stable whatever the hole's shape. */
export function describeSrcSeqGap(g: SrcSeqGap): string {
  const genTag = (gen?: number): string => (gen === undefined ? '' : `/g${gen}`)
  const frame = (f: { type?: string; seq?: number; srcSeq?: number; gen?: number }): string =>
    `${f.type ?? '?'}@seq${f.seq ?? '?'}/src${f.srcSeq ?? '?'}${genTag(f.gen)}`
  const skipped = g.skipped.map((f) => `${f.reason}:${frame(f)}`).join(',')
  const gen = g.gen === undefined ? '' : ` gen=${g.gen}`
  const o = g.ownerSkipped
  const owner = o ? ` ownerSkipped=${o.count}${o.gen === undefined ? '' : `@g${o.gen}`}` : ''
  return `type=${g.type ?? '?'} seq=${g.seq ?? '?'} prevSeq=${g.prevSeq ?? '?'}${gen} skipped=[${skipped}]${owner}`
}
