import type {
  SessionEvent, ToolKind, EvUser, EvTurnStart, EvTextDelta, EvThinkingDelta, EvToolCall, EvToolResult, QueuedItem,
  PromptContext, PromptOrigin, RuleSuggestion, MemoryFile, ErrorKind,
} from './events'
import type { McpServerState } from '@/api/types'
import type { ContextUsageExact } from '@/lib/contextWindow'
import { type PromptStage, advancesStage, canStall } from './promptStage'
import { toolLabel } from './toolSummary'
import { clientLogger } from '@/obs/logger'

/** Sentinel id for the optimistic user turn seeded before the SDK echoes the prompt. */
export const OPTIMISTIC_USER_ID = 'optimistic:user'

// Synthetic id prefix for sent-but-unconfirmed prompts in `pendingSent`. The
// trailing integer is the monotonic send-order sequence (`pendingSentSeq`), which
// the drain path relies on to enforce FIFO durability.
const PENDING_ID_PREFIX = 'pending:'
const pendingSeq = (p: { id: string }): number => Number(p.id.slice(PENDING_ID_PREFIX.length))

/** Id prefix for a synthetic turn created by a `notice` event (see the `notice` case). */
const NOTICE_TURN_PREFIX = 'notice-turn:'
/** A notice turn older than this, relative to the newest arrival, collapses into a count. */
const NOTICE_COLLAPSE_AGE_MS = 24 * 60 * 60 * 1000

/** True for a turn that is a sent-but-unconfirmed prompt still awaiting its echo. */
/** A sent-but-unconfirmed (optimistic) user bubble — no server echo has adopted it yet. */
export const isPendingTurn = (t: Turn): boolean => t.role === 'user' && t.id.startsWith(PENDING_ID_PREFIX)

// ── Block types ───────────────────────────────────────────────────────────────

export type Block =
  | { kind: 'text';       id: string; text: string; ts?: number }
  | { kind: 'thinking';   id: string; text: string; ts?: number }
  | { kind: 'image';      id: string; images: Array<{ url: string; mime: string; name: string }>; ts?: number }
  | { kind: 'tool';       id: string; toolId: string; name: string; toolKind: ToolKind; input: Record<string, unknown>; result?: { ok: boolean; payload: Record<string, unknown>; ts?: number }; ts?: number }
  | { kind: 'permission'; id: string; permId: string; tool: string; toolKind: ToolKind; input: Record<string, unknown>; plan: boolean; alwaysAllowed?: boolean; items?: string[] | null; ruleSuggestions?: RuleSuggestion[]; sessionGrantEffective?: boolean; ts?: number }
  // `answeredVia` names where a question was answered when not in ViberPit ('claude_app').
  | { kind: 'question';   id: string; questionId: string; header: string; question: string; options: Array<Record<string, unknown>>; multiSelect: boolean; live?: boolean; orphaned?: boolean; answered?: string[]; answeredVia?: string; ts?: number }
  // `perm` is set on the echo of a permission answered in the Claude app: the card it
  // stands for, so the outcome frame that follows can rewrite the line.
  | { kind: 'notice';     id: string; text: string; perm?: Extract<Block, { kind: 'permission' }>; ts?: number }
  // `errorKind` (not `kind`, the block discriminant) is the event's `kind` (D-19).
  | { kind: 'error';      id: string; code: string; message: string; resetsAt?: string | null; errorKind?: ErrorKind; ts?: number }
  | { kind: 'recovering'; id: string; message: string; ts?: number }
  // A proactive watch notice (see EvNotice) — distinct from the plain-text 'notice'
  // banner above, which is a client-local transient (e.g. "Model → sonnet"). Named
  // `noticeKind` (not `kind`) to avoid colliding with the block discriminant.
  | { kind: 'noticeCard';      id: string; noticeKind: string; title: string; body: string; url?: string | null; watchId?: string | null; ts?: number }
  // A run of older noticeCard turns folded into a count — see the `notice` case.
  | { kind: 'noticeCollapsed'; id: string; count: number; ts?: number }

// ── Turn ─────────────────────────────────────────────────────────────────────

// `ordinal` is the server's turn index in the `?before=` cursor space (disk replay only;
// live turns have none). It is NOT used to order rendering — arrival order is — only to
// verify that page merges kept order (transcript.order.* telemetry).
//
// `ownerPrefix` marks a user turn the server prepended to a page whose head lands
// mid-logical-turn (see EvUser.ownerPrefix). It is the ONLY order signal a user turn
// carries: user turns have no ordinal, so a misplaced prompt — the actual #1000 bug —
// is invisible to the ordinal scan and detectable only through this mark.
//
// `pending` is set ONLY on a `pending:N` user turn — a prompt the user has sent that
// no server echo has confirmed yet. It carries how far that prompt has got (see
// promptStage.ts) so the bubble can say "waking session…" instead of nothing at all.
// The real `user` echo adopts the turn and drops the mark; nothing else sets it.
//
// `fabricated` marks an assistant turn created by a block event that arrived before
// the turn's own `turnStart` (see ensureAssistantTurn). Its tail position is a
// placeholder, not a fact: the turnStart that later names this id fixes where the
// turn really begins, and the reducer re-anchors it there (the flag is cleared).
//
// `origin` marks a user turn NOBODY typed — an autopilot nudge, the completion
// nudge, the assistant drawer (see EvUser.origin). Its absence is what entitles a
// turn to the right-aligned "you" bubble, so it rides through every user-turn path
// alongside `ownerPrefix` rather than being read off the raw event at render time.
// Continuations after steering share engineTurnId but have distinct display ids.
// Only the original segment owns the history ordinal.
//
// `anchorUuid` is the CLI transcript uuid this assistant turn can be forked from (D-8,
// see EvTurnAnchor). Set only on the segment that ENDS the engine turn; absent = no
// Fork action.
//
// `promptUuid` is the CLI prompt uuid of a LIVE user turn (D-9 rewind target, see
// EvUserPromptUuid). Absent on a replayed user turn, whose id already is that uuid.
export interface Turn { id: string; engineTurnId?: string; role: 'user' | 'assistant'; blocks: Block[]; model?: string | null; ordinal?: number; ownerPrefix?: boolean; context?: PromptContext; origin?: PromptOrigin; pending?: PromptStage; fabricated?: boolean; anchorUuid?: string; promptUuid?: string }

export type SubThreadTaskStatus = 'running' | 'completed' | 'failed' | 'stopped'
/** Live task state of a Task sub-agent, from subAgentStarted/Progress/Ended. Absent on
 *  a replayed session (the CLI journals no task notices), where the Task tool result
 *  is the only status source — see selectSubAgents. */
export interface SubThreadTask {
  taskId: string; description: string; agentType: string; backgrounded: boolean; depth: number
  status: SubThreadTaskStatus
  startedAt?: number; endedAt?: number
  activity?: string | null; lastTool?: string | null
  totalTokens?: number | null; toolUses?: number | null; durationMs?: number | null
  summary?: string | null
}
/** A self-contained conversation thread (the main transcript, or one sub-agent). */
export type BackgroundTaskStatus = 'running' | 'completed' | 'failed' | 'stopped'
/** Live state of a backgrounded shell / Monitor / Workflow task (backgroundTaskStarted/
 *  Ended). Live-only: the replay journals no task notices, so the resting view comes
 *  from `Session.backgroundWork` — see selectBackgroundWork. */
export interface BackgroundTaskState {
  taskId: string; description: string; taskType: string; backgrounded: boolean
  status: BackgroundTaskStatus
  startedAt?: number; endedAt?: number
}
export interface SubThread { turns: Turn[]; openBlockId: string | null; model?: string | null; task?: SubThreadTask }

// ── Rotation marker ────────────────────────────────────────────────────────────

/**
 * An account-rotation event, interleaved into the transcript timeline.
 *
 * `afterTurnId` is the id of the last turn that existed when the rotation
 * arrived (or null if no turn had arrived yet). The transcript renders each
 * rotation immediately after its anchor turn, reproducing real arrival order
 * without needing per-turn timestamps. A null anchor renders at the very top.
 */
export interface RotationMarker {
  from: string
  to: string
  reason?: string
  afterTurnId: string | null
}

/**
 * The latest rewind (D-9), shown as a divider at the transcript's tail where the cut
 * turns were, with Undo. Live-only (the replay follows the cut chain and never
 * re-emits it), so it survives a replayReset; it goes on the next prompt or undo.
 */
export interface RewindMarker { rewindId: string; filesRestored: string[] }

// ── State ─────────────────────────────────────────────────────────────────────

/** Latest result's token/cost footprint (consumed by lib/contextWindow helpers). */
export interface UsageSnapshot {
  input: number
  output: number
  cacheRead: number
  costUsd: number
}

/** A toolResult payload parked pending its (not-yet-arrived) toolCall block. */
export interface OrphanToolResult { ok: boolean; payload: Record<string, unknown>; ts?: number }

/**
 * Cap on parked orphan toolResults (bounded FIFO, oldest evicted first). Orphans arise
 * from frame reordering around a reconnect/heal boundary — the result usually arrives
 * within moments of its toolCall, so a small cap is plenty and keeps a pathological
 * stream of unmatched results from growing state without bound.
 */
export const ORPHAN_TOOL_RESULT_CAP = 50

export interface TranscriptState {
  turns: Turn[]
  openBlockId: string | null    // id of the open text/thinking block in the active assistant turn
  status: { state: string; count: number }
  title: string | null
  model: string | null          // current model id (from sessionMeta / replay)
  usage: UsageSnapshot | null   // most recent result's token/cost snapshot
  contextUsage: ContextUsageExact | null  // exact ctx-window occupancy (SDK /context data); preferred over `usage` for the ctx% readout
  mcpServers: McpServerState[] | null  // live MCP connection status (mcpStatus event); null until first report; survives replayReset
  memoryFiles: MemoryFile[] | null  // the memory files the CLI loaded, in its order (contextUsage, D-13); null until an engine reports a set; survives replayReset
  replaying: boolean            // true until replayComplete
  earliestTurn: number          // lowest turn ordinal currently loaded (0 = at session start)
  totalTurns: number            // total turns in the on-disk transcript
  loadingOlder: boolean         // a prepend fetch is in flight
  error: { code: string; message: string; resetsAt?: string | null } | null
  queued: QueuedItem[]           // prompts waiting in the server-side queue
  rotations: RotationMarker[]   // account rotations, anchored into the timeline
  rewind: RewindMarker | null   // the latest rewind's divider (D-9); survives replayReset
  replayFor: string | null      // a rewind this view can't show without a fresh replay; the runtime re-attaches once per value
  subAgents: Record<string, SubThread>   // keyed by the spawning Task toolId
  backgroundTasks: Record<string, BackgroundTaskState>   // keyed by the launching tool-use id (#2635)
  latestSuggestions: string[]  // next-prompt chips for the current idle turn
  condense: { active: boolean; expectedMs: number } | null
  pendingSent: { id: string; text: string }[]  // sent-but-unconfirmed-on-disk prompts (FIFO); survives replayReset
  pendingSentSeq: number                        // monotonic counter for stable synthetic ids
  returnedPrompt: { text: string } | null       // the last prompt acked `failed` (not delivered, never retried): the composer refills an empty box with it (D-16a); a fresh object per return
  hadReset: boolean                             // true after a replayReset; guards re-assert on replayComplete
  orphanToolResults: Record<string /* toolId */, OrphanToolResult>  // toolResults with no matching block yet (main thread or any sub-thread); cleared on replayReset
  // Double-buffer: the previously-rendered transcript, captured on a replayReset of a
  // non-empty view and served (via selectVisibleTurns/selectVisibleSubAgents) while the
  // following replay rebuilds `turns`/`subAgents` invisibly. Swapped out (cleared) on
  // replayComplete. Empty on first attach, so a fresh session behaves exactly as before.
  staleTurns: Turn[]
  staleSubAgents: Record<string, SubThread>
  // The open asks (live questions, permissions) on screen when a replay began. The
  // replay rebuilds the transcript WITHOUT them — the server re-sends each as its own
  // frame after replayComplete — so until they are back, `selectAskTurns` serves these
  // to the pinned panels and the cards never unmount mid-answer. Dropped per ask on
  // its resolution, and wholesale by `_releaseHeldAsks` (the runtime's grace timer).
  heldAsks: Block[]
}

export const initialTranscript: TranscriptState = {
  turns: [],
  openBlockId: null,
  status: { state: 'idle', count: 0 },
  title: null,
  model: null,
  usage: null,
  contextUsage: null,
  mcpServers: null,
  memoryFiles: null,
  replaying: true,
  earliestTurn: 0,
  totalTurns: 0,
  loadingOlder: false,
  error: null,
  queued: [],
  rotations: [],
  rewind: null,
  replayFor: null,
  subAgents: {},
  backgroundTasks: {},
  latestSuggestions: [],
  condense: null,
  pendingSent: [],
  pendingSentSeq: 0,
  returnedPrompt: null,
  hadReset: false,
  orphanToolResults: {},
  staleTurns: [],
  staleSubAgents: {},
  heldAsks: [],
}

/** Shared empty references for cleared double-buffer slots (referential stability). */
const EMPTY_TURNS: Turn[] = []
const EMPTY_SUBAGENTS: Record<string, SubThread> = {}

/**
 * Park an orphan toolResult (no matching tool block anywhere yet). Bounded FIFO: JS
 * object key order is insertion order, so evicting `Object.keys(buffer)[0]` evicts the
 * oldest entry without needing a separate ordering structure.
 */
function parkOrphanResult(
  buffer: Record<string, OrphanToolResult>,
  toolId: string,
  result: OrphanToolResult,
): Record<string, OrphanToolResult> {
  let next = buffer
  if (!(toolId in buffer) && Object.keys(buffer).length >= ORPHAN_TOOL_RESULT_CAP) {
    next = { ...buffer }
    const evicted = Object.keys(buffer)[0]
    delete next[evicted]
    // An evicted orphan is a toolResult LOST FOREVER (its tool block renders resultless).
    // The cap should never be hit in practice, so surface every eviction to the obs sink —
    // a burst here means the stream is delivering results without their calls at scale,
    // which is a pipeline bug, not noise. (Telemetry only; state stays pure.)
    clientLogger.warn(`transcript.orphan.evicted toolId=${evicted} cap=${ORPHAN_TOOL_RESULT_CAP}`)
  }
  return { ...next, [toolId]: result }
}

/**
 * If `toolId` has a parked orphan result and a block for it exists in `turns` without a
 * result yet, apply it and remove the entry from the buffer. Returns null when there is
 * nothing to consume, so callers can skip publishing a new state (referential stability).
 */
function consumeOrphanResult(
  turns: Turn[],
  toolId: string,
  orphan: Record<string, OrphanToolResult>,
): { turns: Turn[]; orphan: Record<string, OrphanToolResult> } | null {
  const pending = orphan[toolId]
  if (!pending) return null
  let applied = false
  const nextTurns = turns.map((turn) => {
    const blockIdx = turn.blocks.findIndex((b) => b.kind === 'tool' && b.toolId === toolId && !b.result)
    if (blockIdx === -1) return turn
    applied = true
    return {
      ...turn,
      blocks: turn.blocks.map((b, i) => (i === blockIdx && b.kind === 'tool' ? { ...b, result: pending } : b)),
    }
  })
  if (!applied) return null
  const restOrphan = { ...orphan }
  delete restOrphan[toolId]
  return { turns: nextTurns, orphan: restOrphan }
}

/** Coerce a possibly-missing numeric usage field to a finite number (0 when absent). */
function num(v: unknown): number {
  return typeof v === 'number' && Number.isFinite(v) ? v : 0
}

// ── Local (UI-only) synthetic actions ────────────────────────────────────────

export type LocalAction =
  // `decision` present = THIS user decided (confirmed send): clear the card and
  // leave a notice saying what was granted. Absent = clear silently.
  | { type: '_resolvePermission'; permId: string; decision?: 'allow' | 'deny' | 'always' }
  | { type: '_resolveQuestion';   questionId: string; selected?: string[] }
  | { type: '_clearError' }
  | { type: '_seedUserPrompt';    text: string }
  | { type: '_rotation';          from: string; to: string; reason?: string }
  | { type: '_notice'; text: string }
  | { type: '_clear';  text: string }
  | { type: '_prependHistory'; events: SessionEvent[]; earliestTurn: number }
  | { type: '_setLoadingOlder'; value: boolean }
  | { type: '_trackSentPrompt'; text: string; stage?: PromptStage }
  | { type: '_promptStage'; stage: PromptStage }
  | { type: '_promptHeld'; text: string }
  | { type: '_promptStalled' }
  | { type: '_rewindExpired'; rewindId: string }
  | { type: '_releaseHeldAsks' }

// ── Helpers ───────────────────────────────────────────────────────────────────

/** Return the index of a turn by id, or -1 if not found. */
function findTurnIdx(turns: Turn[], id: string): number {
  return turns.findIndex((t) => t.id === id)
}

/**
 * A turn id is NOT unique across roles — look turns up BY ROLE, never by id alone.
 *
 * Claude mints a fresh id for every user echo (`claude_driver.py` `_start_turn`), so
 * one id meant one turn meant one role and a bare `findTurnIdx` was safe. Codex does
 * not: its app-server reuses ONE native turn id for the user's prompt AND the agent's
 * reply, so `ensureAssistantTurn` adopted the USER's turn and every agent message was
 * appended as a block inside it. `Turn` picks its renderer from `turn.role` (blocks
 * carry no role of their own), so agent prose rendered in a `UserBubble` — right-aligned
 * and blue, pixel-identical to something the human typed — and the next prompt sharing
 * that id upserted the turn, deleting the agent's blocks outright.
 *
 * The suffix is only ever taken by whichever role arrives SECOND, so the engine's bare
 * id stays on the turn that claimed it and Claude's ids are untouched.
 */
const ROLE_TURN_SUFFIX = { user: '#user', assistant: '#agent' } as const

/** Whether `t` is `role`'s half of engine turn `id` — under its bare id, its engine
 *  id, or the role-suffixed id `newRoleTurnId` minted. The transcript search (D-11)
 *  resolves a hit's `turnId` to a rendered turn through this same rule. */
export function turnHoldsEngineTurn(t: Turn, id: string, role: Turn['role']): boolean {
  return t.role === role && (t.engineTurnId === id || t.id === id || t.id === id + ROLE_TURN_SUFFIX[role])
}

/** Index of the turn carrying `role`'s half of engine turn `id`, or -1. */
function findRoleTurnIdx(turns: Turn[], id: string, role: Turn['role']): number {
  for (let i = turns.length - 1; i >= 0; i--) {
    if (turnHoldsEngineTurn(turns[i], id, role)) return i
  }
  return -1
}

/** The id to create `role`'s turn for engine turn `id` under — the bare id unless
 *  the other role already claimed it. */
function newRoleTurnId(turns: Turn[], id: string, role: Turn['role']): string {
  return findTurnIdx(turns, id) === -1 ? id : id + ROLE_TURN_SUFFIX[role]
}

/**
 * Every way a merged transcript can be out of order, from one pass.
 *
 * The three ordinal classes compare ADJACENT ordinal-bearing turns (turns without an
 * ordinal — live, user, tool-result-only — are skipped), so they can only be produced by
 * a merge that placed a disk-replayed turn wrong relative to another. They are disjoint
 * and exhaustive: any adjacency that is not `prev.ordinal + 1 === this` is exactly one of
 * them.
 *
 * `pinned` is the fourth class and the only one that sees USER turns. It exists because
 * the ordinal scan is structurally blind to the bug it was built for: the element
 * misplaced by the pre-#1000 merge rule was always the server's owning-prompt prefix, a
 * user turn, which carries no ordinal — replaying the production shape through the old
 * and new merge rules yields identical ordinal sequences either way.
 */
export interface OrderAnomalies {
  /** Adjacent ordinals running BACKWARDS — server/cursor skew, or a bad splice. */
  violations: Array<[string, string]>
  /** A HOLE: ordinals ascend but skip. A page resolving after a heal's replayComplete
   *  splices a non-adjacent older page; order looks fine and the gap is never re-fetched. */
  gaps: Array<[string, string]>
  /** Two turns claiming the SAME ordinal — the transcript was rewritten under a loaded
   *  page (compaction/resume), so the cursor space the page was fetched in no longer holds. */
  dupes: Array<[string, string]>
  /** Ids of owner-prefix user turns pinned AFTER loaded content. A prefix is the head of
   *  the window it prefixes; with disk content already above it, its real position is
   *  either above (so this copy is a stale boundary duplicate) or in an unloaded hole.
   *  This is the check that fires on the #1000 production shape. */
  pinned: string[]
}

export function findOrderAnomalies(turns: Turn[]): OrderAnomalies {
  const out: OrderAnomalies = { violations: [], gaps: [], dupes: [], pinned: [] }
  let prev: Turn | null = null
  let sawOrdinal = false
  for (const t of turns) {
    if (t.role === 'user' && t.ownerPrefix && sawOrdinal) out.pinned.push(t.id)
    if (t.ordinal === undefined) continue
    sawOrdinal = true
    if (prev !== null) {
      const p = prev.ordinal as number
      if (t.ordinal < p) out.violations.push([prev.id, t.id])
      else if (t.ordinal === p) out.dupes.push([prev.id, t.id])
      else if (t.ordinal > p + 1) out.gaps.push([prev.id, t.id])
    }
    prev = t
  }
  return out
}

/**
 * Log each anomaly class a merge produced, one line per class, uniform shape:
 * `transcript.order.<kind> count=<n> first=<ids> earliestTurn=<n> phase=<prepend|replay>`
 * so `transcript.order.` greps them all while each class stays independently countable.
 *
 * Counts are an UPPER BOUND, not an incidence count: this runs inside
 * `transcriptReducer`, which React may invoke more than once per action (StrictMode
 * double-invoke, concurrent-render replay), so one merge can log the same anomaly twice.
 * Read them as "this class occurred", not as "it occurred N times".
 */
function warnIfOutOfOrder(turns: Turn[], earliestTurn: number, phase: 'prepend' | 'replay'): void {
  const { violations, gaps, dupes, pinned } = findOrderAnomalies(turns)
  const tail = `earliestTurn=${earliestTurn} phase=${phase}`
  const warn = (kind: string, count: number, first: string): void => {
    if (count === 0) return
    clientLogger.warn(`transcript.order.${kind} count=${count} first=${first} ${tail}`)
  }
  // `first` names the offending adjacency with a glyph for its relation, so the sample
  // in the log line is self-describing: a>b backwards, a..b hole, a=b same ordinal.
  const pair = (pairs: Array<[string, string]>, sep: string): string =>
    pairs.length === 0 ? '' : `${pairs[0][0]}${sep}${pairs[0][1]}`
  warn('violation', violations.length, pair(violations, '>'))
  warn('gap', gaps.length, pair(gaps, '..'))
  warn('dupe', dupes.length, pair(dupes, '='))
  warn('prefixPinned', pinned.length, pinned[0] ?? '')
}

/**
 * Return a new turns array with the turn at `idx` replaced by the result of
 * `fn`. Turns before and after are referentially identical (important for
 * React.memo stability).
 */
function replaceTurn(turns: Turn[], idx: number, fn: (t: Turn) => Turn): Turn[] {
  const next = [...turns]
  next[idx] = fn(next[idx])
  return next
}

const EMPTY_THREAD: SubThread = { turns: [], openBlockId: null }

/** The sub-thread for `pid`, created empty when absent. */
function threadOf(state: TranscriptState, pid: string): SubThread {
  return state.subAgents[pid] ?? EMPTY_THREAD
}

/**
 * Append `block` to the LAST assistant turn of a sub-thread (creating one — id
 * `card:<block.id>` — when the thread has no assistant turn yet). Used to mirror a
 * sub-agent's permission/question card into its own thread while the main transcript
 * keeps its copy; both are keyed by permId/questionId so resolution clears both.
 */
function appendCardToThread(thread: SubThread, block: Block): SubThread {
  const idx = [...thread.turns].reverse().findIndex((t) => t.role === 'assistant')
  if (idx === -1) {
    return { ...thread, turns: [...thread.turns, { id: `card:${block.id}`, role: 'assistant', blocks: [block], fabricated: true }] }
  }
  const at = thread.turns.length - 1 - idx
  const turn = thread.turns[at]
  const dupe = turn.blocks.some((b) => b.id === block.id)
  if (dupe) return thread
  return { ...thread, turns: replaceTurn(thread.turns, at, (t) => ({ ...t, blocks: [...t.blocks, block] })) }
}

/**
 * The subAgents map after mirroring `block` into `pid`'s sub-thread, unchanged when
 * `pid` is null (the block came from the main thread, not a sub-agent). Shared by
 * permissionRequest and question — both mirror a freshly-appended card into its
 * spawning Task's own thread the same way.
 */
function mirrorCard(state: TranscriptState, pid: string | null | undefined, block: Block): Record<string, SubThread> {
  return pid
    ? { ...state.subAgents, [pid]: appendCardToThread(threadOf(state, pid), block) }
    : state.subAgents
}

/** Map every sub-thread's turns through `fn`; returns the same object when nothing changed. */
function mapSubThreadTurns(subAgents: Record<string, SubThread>, fn: (turns: Turn[]) => Turn[]): Record<string, SubThread> {
  let changed = false
  const next: Record<string, SubThread> = {}
  for (const [pid, thread] of Object.entries(subAgents)) {
    const turns = fn(thread.turns)
    if (turns !== thread.turns) changed = true
    next[pid] = turns === thread.turns ? thread : { ...thread, turns }
  }
  return changed ? next : subAgents
}

/**
 * Remove a decided permission's block. Shared by the optimistic local
 * `_resolvePermission` (confirmed decision send) and the server's
 * `permissionResolved` frame (authoritative; clears the block a mid-turn
 * reattach's ring resupply recreates). Also walks every sub-thread, since a
 * sub-agent's permission card is mirrored into its own thread (see
 * `appendCardToThread`) and both copies share the permId. Returns the same
 * state reference when no matching block exists anywhere.
 */
/** The main-turn copy of an open permission (or its held copy, see `heldAsks`), or null. */
function findPermissionBlock(state: TranscriptState, permId: string): Extract<Block, { kind: 'permission' }> | null {
  for (const b of [...state.turns.flatMap((t) => t.blocks), ...state.heldAsks]) {
    if (b.kind === 'permission' && b.permId === permId) return b
  }
  return null
}

/** One key space for asks: a question and a permission never share an id. */
const askKey = (b: Block): string =>
  b.kind === 'permission' ? `perm:${b.permId}` : b.kind === 'question' ? `q:${b.questionId}` : b.id

/** The open asks in `turns`: live questions and undecided permissions, deduped. */
function openAsks(turns: Turn[]): Block[] {
  const seen = new Set<string>()
  return turns.flatMap((t) => t.blocks).filter((b) => {
    if (!(b.kind === 'permission' || (b.kind === 'question' && b.live))) return false
    const k = askKey(b)
    if (seen.has(k)) return false
    seen.add(k)
    return true
  })
}

/**
 * The turns the pinned ask panels read: `turns`, plus the held asks (`heldAsks`) as
 * one trailing turn until EVERY held ask is open in `turns` again. Not just the
 * missing ones: a group's questions are re-sent one frame at a time, and showing the
 * partial group would swap the panel between a single card and a carousel —
 * remounting the cards it means to keep. `held` absent (a test double) = `turns`.
 */
export function selectAskTurns(turns: Turn[], held: Block[] | undefined): Turn[] {
  if (!held || held.length === 0) return turns
  const open = new Set(openAsks(turns).map(askKey))
  if (held.every((b) => open.has(askKey(b)))) return turns
  return [...turns, { id: 'held-asks', role: 'assistant', blocks: held, fabricated: true }]
}

/** `state` without the held copy of ask `key` — it was answered or withdrawn. */
function dropHeld(state: TranscriptState, key: string): TranscriptState {
  const heldAsks = state.heldAsks.filter((b) => askKey(b) !== key)
  return heldAsks.length === state.heldAsks.length ? state : { ...state, heldAsks }
}

/**
 * The one line a decided permission leaves behind. The card vanished on Allow /
 * Deny with no echo of what was granted (2026-09-29 critique, P0) — this is the
 * record. Plan gates speak in plan terms; everything else names the request the
 * way the card did, so the echo matches what was read.
 */
function permissionDecisionText(
  block: Extract<Block, { kind: 'permission' }>, decision: 'allow' | 'deny' | 'always',
): string {
  if (block.plan) return decision === 'deny' ? 'Kept planning' : 'Approved plan — running'
  const verb = decision === 'allow' ? 'Allowed' : decision === 'deny' ? 'Denied' : 'Always allowed'
  return `${verb} ${toolLabel(block.tool, block.toolKind, block.input)}`
}

/**
 * Append a client-local transient notice as its own assistant turn ("Model → sonnet").
 * `block` replaces the default notice block (an answered-in-the-Claude-app line).
 */
function appendNotice(state: TranscriptState, text: string, block?: Block): TranscriptState {
  const id = `notice:${state.turns.length}`
  return {
    ...state,
    turns: [...state.turns, { id, role: 'assistant', blocks: [block ?? { kind: 'notice', id: `${id}:n`, text }] }],
    openBlockId: null,
  }
}

/**
 * The line a permission answered in the Claude app (`via: 'claude_app'`) leaves
 * behind. The first frame (`allowed` null) only says where it was answered; the
 * outcome frame that follows rewrites the same line, keyed by permId, so a ring
 * resupply replaying every frame still leaves one line and no live card.
 */
function answeredElsewhere(state: TranscriptState, permId: string, allowed: boolean | null): TranscriptState {
  const id = `rc:${permId}`
  const s = removePermissionBlock(state, permId)
  const old = s.turns.flatMap((t) => t.blocks).find((b) => b.id === id)
  const perm = old?.kind === 'notice' ? old.perm : findPermissionBlock(state, permId)
  if (!perm || (old && allowed === null)) return s
  const text = allowed === null
    ? `Answered in the Claude app: ${perm.plan ? 'plan approval' : toolLabel(perm.tool, perm.toolKind, perm.input)}`
    : `${permissionDecisionText(perm, allowed ? 'allow' : 'deny')} — answered in the Claude app`
  const notice: Block = { kind: 'notice', id, text, perm }
  return old
    ? { ...s, turns: s.turns.map((t) => (t.blocks.includes(old) ? { ...t, blocks: t.blocks.map((b) => (b === old ? notice : b)) } : t)) }
    : appendNotice(s, text, notice)
}

function removePermissionBlock(prev: TranscriptState, permId: string): TranscriptState {
  const state = dropHeld(prev, `perm:${permId}`)
  const strip = (turns: Turn[]): Turn[] => {
    let changed = false
    const next = turns.map((turn) => {
      const hasIt = turn.blocks.some((b) => b.kind === 'permission' && b.permId === permId)
      if (!hasIt) return turn
      changed = true
      return { ...turn, blocks: turn.blocks.filter((b) => !(b.kind === 'permission' && b.permId === permId)) }
    })
    return changed ? next : turns
  }
  const turns = strip(state.turns)
  const subAgents = mapSubThreadTurns(state.subAgents, strip)
  if (turns === state.turns && subAgents === state.subAgents) return state
  return { ...state, turns, subAgents }
}

/**
 * Resolve a question IN PLACE — mark it answered and no longer live, keeping it
 * at its original position in the turn that asked it. The server delivers the
 * answer only as a tool result (never echoed as a user turn), so the client used
 * to fake a user bubble appended at the transcript TAIL. But the agent continues
 * the turn that asked the question, which sits ABOVE that tail bubble, so every
 * post-answer update rendered above the user's answer — the answer looked stranded
 * at the bottom. Keeping the answered question inline anchors it chronologically:
 * the resolved card renders where it was asked, and all continuation lands after it.
 *
 * Shared by the optimistic local `_resolveQuestion` (confirmed answer send) and the
 * server's `questionResolved` frame (authoritative; re-resolves the block a mid-turn
 * reattach's ring resupply recreates). Returns the same state reference when no
 * matching block exists.
 */
function resolveQuestionInPlace(prev: TranscriptState, questionId: string, answered: string[], via?: string): TranscriptState {
  const state = dropHeld(prev, `q:${questionId}`)
  const resolve = (turns: Turn[]): Turn[] => {
    let changed = false
    const next = turns.map((turn) => {
      const hasIt = turn.blocks.some((b) => b.kind === 'question' && b.questionId === questionId)
      if (!hasIt) return turn
      changed = true
      return {
        ...turn,
        blocks: turn.blocks.map((b) =>
          // An answered-elsewhere question resolves twice: labels unknown, then read
          // off the tool result. The stream (and any ring resupply) keeps that order.
          b.kind === 'question' && b.questionId === questionId ? { ...b, live: false, answered, answeredVia: via } : b),
      }
    })
    return changed ? next : turns
  }
  const turns = resolve(state.turns)
  const subAgents = mapSubThreadTurns(state.subAgents, resolve)
  if (turns === state.turns && subAgents === state.subAgents) return state
  return { ...state, turns, subAgents }
}

/**
 * Undo an optimistic `resolveQuestionInPlace` when the server refuses the answer
 * (QUESTION_NOT_OWNED / QUESTION_NOT_PENDING, #2206): the client resolves the card the
 * moment the WS frame is sent, before any reply, so a refusal must put it back to
 * `live: true` with no `answered` labels — otherwise the error banner sits above a card
 * that still reads as answered while the server lists the question pending again.
 * Sibling of `resolveQuestionInPlace`; returns the same state reference when no
 * matching block exists.
 */
function restoreQuestionInPlace(state: TranscriptState, questionId: string): TranscriptState {
  const restore = (turns: Turn[]): Turn[] => {
    let changed = false
    const next = turns.map((turn) => {
      const hasIt = turn.blocks.some((b) => b.kind === 'question' && b.questionId === questionId)
      if (!hasIt) return turn
      changed = true
      return {
        ...turn,
        blocks: turn.blocks.map((b) =>
          b.kind === 'question' && b.questionId === questionId ? { ...b, live: true, answered: undefined } : b),
      }
    })
    return changed ? next : turns
  }
  const turns = restore(state.turns)
  const subAgents = mapSubThreadTurns(state.subAgents, restore)
  if (turns === state.turns && subAgents === state.subAgents) return state
  return { ...state, turns, subAgents }
}

/**
 * Ensure an ASSISTANT turn exists at turnId; if it doesn't, append an empty assistant
 * turn at the TAIL and count it. A block event with no preceding turnStart means the
 * frame reached us out of order (an attach re-emit of a pending ask/error whose turn
 * fell outside the replay window, a delta for an evicted turn) — the fabricated turn
 * may render far from where its content belongs, so it is marked `fabricated` and
 * `anchorTurnStart` moves it once its turnStart says where it begins.
 *
 * Logged at `info`, not `warn`: this is a handled recovery path, kept as order telemetry
 * in client_logs. `warn` is the auto-error ingest floor, so it filed one issue per event
 * type (#1978, #2071, #1678, #1818) for a condition nothing is wrong with.
 *
 * The lookup is role-scoped (see `findRoleTurnIdx`): a user turn holding this same id
 * is NOT the agent's turn, and adopting it would file agent output under the human's
 * name. Returns [nextTurns, idx].
 */
function ensureAssistantTurn(turns: Turn[], turnId: string, evType: string, blockId?: string): [Turn[], number] {
  // Re-supplied tools/questions/permissions belong to their existing segment.
  if (blockId !== undefined) {
    const existing = turns.findIndex((t) => t.role === 'assistant' && t.blocks.some((b) => b.id === blockId))
    if (existing !== -1) return [turns, existing]
  }
  const idx = findRoleTurnIdx(turns, turnId, 'assistant')
  if (idx !== -1) {
    // A native turn can keep running after a steering prompt. Give its new
    // output a display segment below that prompt instead of growing the old
    // assistant bubble above it. Unacknowledged/queued prompts aren't boundaries.
    const boundary = turns.slice(idx + 1).findLast((t) =>
      t.role === 'user' && !isPendingTurn(t) && t.id !== OPTIMISTIC_USER_ID)
    if (!boundary) return [turns, idx]
    const previous = turns[idx]
    const id = `${turnId}#after:${boundary.id}`
    return [[...turns, { id, engineTurnId: turnId, role: 'assistant',
      blocks: [], model: previous.model }], turns.length]
  }
  clientLogger.info(`transcript.turn.fabricated type=${evType} turnId=${turnId}`)
  const id = newRoleTurnId(turns, turnId, 'assistant')
  return [[...turns, { id, role: 'assistant', blocks: [], fabricated: true }], turns.length]
}

/**
 * A turnStart for a turn that already exists. Normally idempotent (replay overlap,
 * resupply dedup). For a FABRICATED turn it is the first authoritative word on where
 * the turn begins: the placeholder was appended wherever the tail happened to be,
 * and anything that arrived since — above all the user prompt this turn answers —
 * belongs ABOVE it. Session bce4b626 (2026-09-05 05:53): a mid-turn reattach
 * re-emitted the pending question ahead of the open-turn resupply, the question
 * fabricated the assistant turn, the re-supplied prompt landed under it, and every
 * later delta grew the turn above the prompt. Move the turn (blocks intact) to the
 * tail — the arrival-order position its turnStart has now — and clear the mark.
 * Returns the same array when nothing moves.
 */
function anchorTurnStart(turns: Turn[], idx: number): Turn[] {
  const turn = turns[idx]
  if (!turn.fabricated) return turns
  const anchored: Turn = { ...turn }
  delete anchored.fabricated
  if (idx === turns.length - 1) return replaceTurn(turns, idx, () => anchored)
  return [...turns.slice(0, idx), ...turns.slice(idx + 1), anchored]
}

/**
 * Build the blocks for a user turn: the text block, plus one image block when the
 * event carries attachments. Single-sourced so every user-turn path (append,
 * optimistic-seed adoption, sub-thread) renders attachments identically. The image
 * `url` is used verbatim as an <img> src — a serve URL live, a `data:` URL on replay.
 */
function userTurnBlocks(turnId: string, text: string, images?: EvUser['images'], ts?: number): Block[] {
  const blocks: Block[] = [{ kind: 'text', id: `${turnId}:u`, text, ts }]
  if (images && images.length) blocks.push({ kind: 'image', id: `${turnId}:img`, images, ts })
  return blocks
}

/**
 * Build a user turn. Every user-turn path (append, upsert, optimistic-seed adoption,
 * pending adoption, sub-thread) goes through here so the server's boundary-prefix mark
 * travels with the turn from exactly one place — and so an upsert that re-emits the SAME
 * prompt without the mark (the page holding its real position finally loaded) clears it.
 */
function userTurn(turnId: string, blocks: Block[], ownerPrefix?: boolean, context?: PromptContext, origin?: PromptOrigin): Turn {
  return { id: turnId, role: 'user', blocks, ...(ownerPrefix ? { ownerPrefix: true } : {}), ...(context ? { context } : {}), ...(origin ? { origin } : {}) }
}

// ── Thread-scoped reducer ─────────────────────────────────────────────────────

type BlockEvent = EvUser | EvTurnStart | EvTextDelta | EvThinkingDelta | EvToolCall | EvToolResult

const BLOCK_EVENT_TYPES: ReadonlySet<string> = new Set([
  'user', 'turnStart', 'textDelta', 'thinkingDelta', 'toolCall', 'toolResult',
])

/** Apply a block-bearing event to a single thread. Returns the same `thread` reference on a no-op. */
function applyToThread(thread: SubThread, ev: BlockEvent): SubThread {
  switch (ev.type) {
    case 'user': {
      const { text } = ev
      // Older Codex live/saved events reused the native turn id for steering;
      // their source UUID still identifies the individual prompt.
      const turnId = ev.srcUuid ?? ev.turnId
      const blocks = userTurnBlocks(turnId, text, ev.images, ev.ts)
      const idx = findRoleTurnIdx(thread.turns, turnId, 'user')
      const turns =
        idx === -1
          ? [...thread.turns, userTurn(newRoleTurnId(thread.turns, turnId, 'user'), blocks, ev.ownerPrefix, ev.context, ev.origin)]
          : replaceTurn(thread.turns, idx, (t) => userTurn(t.id, blocks, ev.ownerPrefix, ev.context, ev.origin))
      return { turns, openBlockId: null }
    }

    case 'turnStart': {
      const idx = findRoleTurnIdx(thread.turns, ev.turnId, 'assistant')
      if (idx !== -1) {
        const turns = anchorTurnStart(thread.turns, idx)
        if (turns === thread.turns && thread.openBlockId === null) return thread
        return { turns, openBlockId: null }
      }
      return {
        turns: [...thread.turns, { id: newRoleTurnId(thread.turns, ev.turnId, 'assistant'), role: 'assistant', blocks: [] }],
        openBlockId: null,
      }
    }

    case 'textDelta': {
      const { turnId, text } = ev
      const [turns, idx] = ensureAssistantTurn(thread.turns, turnId, ev.type)
      const turn = turns[idx]
      const openBlock = thread.openBlockId
        ? turn.blocks.find((b) => b.id === thread.openBlockId && b.kind === 'text')
        : undefined
      if (openBlock && openBlock.kind === 'text') {
        const nextTurns = replaceTurn(turns, idx, (t) => ({
          ...t,
          blocks: t.blocks.map((b) =>
            b.id === openBlock.id && b.kind === 'text' ? { ...b, text: b.text + text } : b),
        }))
        return { turns: nextTurns, openBlockId: thread.openBlockId }
      }
      const blockId = `${turn.id}:t${turn.blocks.length}`
      const nextTurns = replaceTurn(turns, idx, (t) => ({
        ...t, blocks: [...t.blocks, { kind: 'text', id: blockId, text, ts: ev.ts }],
      }))
      return { turns: nextTurns, openBlockId: blockId }
    }

    case 'thinkingDelta': {
      const { turnId, text } = ev
      const [turns, idx] = ensureAssistantTurn(thread.turns, turnId, ev.type)
      const turn = turns[idx]
      const openBlock = thread.openBlockId
        ? turn.blocks.find((b) => b.id === thread.openBlockId && b.kind === 'thinking')
        : undefined
      if (openBlock && openBlock.kind === 'thinking') {
        const nextTurns = replaceTurn(turns, idx, (t) => ({
          ...t,
          blocks: t.blocks.map((b) =>
            b.id === openBlock.id && b.kind === 'thinking' ? { ...b, text: b.text + text } : b),
        }))
        return { turns: nextTurns, openBlockId: thread.openBlockId }
      }
      const blockId = `${turn.id}:th${turn.blocks.length}`
      const nextTurns = replaceTurn(turns, idx, (t) => ({
        ...t, blocks: [...t.blocks, { kind: 'thinking', id: blockId, text, ts: ev.ts }],
      }))
      return { turns: nextTurns, openBlockId: blockId }
    }

    case 'toolCall': {
      const { turnId, toolId, name, toolKind, input } = ev
      const [turns, idx] = ensureAssistantTurn(thread.turns, turnId, ev.type, toolId)
      const turn = turns[idx]
      if (turn.blocks.some((b) => b.kind === 'tool' && b.toolId === toolId)) {
        // Idempotent replay of a tool we already have. Return the *same* thread
        // reference (skip the re-render) only when nothing would change: the open
        // block is already closed AND `ensureAssistantTurn` reused the array. If
        // either differs, fall through to publish the closed-block/new-turns state.
        if (thread.openBlockId === null && turns === thread.turns) return thread
        return { turns, openBlockId: null }
      }
      const newBlock: Block = { kind: 'tool', id: toolId, toolId, name, toolKind, input, ts: ev.ts }
      const nextTurns = replaceTurn(turns, idx, (t) => ({ ...t, blocks: [...t.blocks, newBlock] }))
      return { turns: nextTurns, openBlockId: null }
    }

    case 'toolResult': {
      const { toolId, ok, payload } = ev
      let found = false
      const nextTurns = thread.turns.map((turn) => {
        const blockIdx = turn.blocks.findIndex((b) => b.kind === 'tool' && b.toolId === toolId)
        if (blockIdx === -1) return turn
        found = true
        return {
          ...turn,
          blocks: turn.blocks.map((b, i) =>
            i === blockIdx && b.kind === 'tool' ? { ...b, result: { ok, payload, ts: ev.ts } } : b),
        }
      })
      if (!found) return thread
      return { turns: nextTurns, openBlockId: thread.openBlockId }
    }
  }
}

// ── Reducer ───────────────────────────────────────────────────────────────────

export function transcriptReducer(
  state: TranscriptState,
  ev: SessionEvent | LocalAction,
): TranscriptState {
  // Route block-bearing events tagged with a parentToolUseId to the spawning
  // Task's sub-thread. Untagged (main-transcript) block events fall through to
  // the full switch below, which carries the richer main-thread behaviour
  // (optimistic-seed adoption, question live-upgrade, inline error blocks).
  if (BLOCK_EVENT_TYPES.has(ev.type)) {
    const pid = (ev as { parentToolUseId?: string | null }).parentToolUseId
    if (pid) {
      const cur = state.subAgents[pid] ?? { turns: [], openBlockId: null }
      const next = applyToThread(cur, ev as BlockEvent)

      // toolResult found no block in this sub-thread: park it instead of dropping it
      // (the buffer is keyed by toolId, which the SDK assigns uniquely across the whole
      // session — so it applies regardless of which thread eventually gets the toolCall).
      if (ev.type === 'toolResult' && next === cur) {
        const { toolId, ok, payload } = ev as EvToolResult
        return { ...state, orphanToolResults: parkOrphanResult(state.orphanToolResults, toolId, { ok, payload, ts: ev.ts }) }
      }

      if (next === cur) return state

      if (ev.type === 'toolCall') {
        const consumed = consumeOrphanResult(next.turns, (ev as EvToolCall).toolId, state.orphanToolResults)
        if (consumed) {
          return {
            ...state,
            subAgents: { ...state.subAgents, [pid]: { ...next, turns: consumed.turns } },
            orphanToolResults: consumed.orphan,
          }
        }
      }

      return { ...state, subAgents: { ...state.subAgents, [pid]: next } }
    }
  }

  switch (ev.type) {
    // ── user ─────────────────────────────────────────────────────────────────
    case 'user': {
      const { text } = ev
      // Older Codex live/saved events reused the native turn id for steering;
      // their source UUID still identifies the individual prompt.
      const turnId = ev.srcUuid ?? ev.turnId
      const blocks = userTurnBlocks(turnId, text, ev.images, ev.ts)

      // A disk replay (replaying=true) re-emitting this prompt proves it is durably
      // on disk → drop the matching pending entry. A live echo (replaying=false)
      // does NOT confirm durability, so it must not consume the buffer.
      //
      // Durability is MONOTONIC in send order: the daemon appends UserMessages in
      // the order it receives them, so a confirmed prompt proves every prompt sent
      // BEFORE it is on disk too. Drop the match AND every older (lower-seq) entry —
      // otherwise a long-since-durable prompt that scrolled out of the replay's tail
      // window lingers in the buffer and replayComplete resurrects it as an
      // untimestamped bubble at the very bottom.
      let pendingSent = state.pendingSent
      if (state.replaying) {
        const pi = pendingSent.findIndex((p) => p.text === text)
        if (pi !== -1) {
          const drainedSeq = pendingSeq(pendingSent[pi])
          pendingSent = pendingSent.filter((p) => pendingSeq(p) > drainedSeq)
        }
      }

      // Adopt an optimistic seed turn if present: re-key it in place to the real
      // server turnId instead of appending a duplicate. Unconditional adoption is
      // safe because a brand-new session starts with an empty replay — the first
      // user event is always the seeded prompt — and only one optimistic turn exists.
      const optIdx = findTurnIdx(state.turns, OPTIMISTIC_USER_ID)
      if (optIdx !== -1) {
        const adoptedId = newRoleTurnId(state.turns, turnId, 'user')
        const nextTurns = replaceTurn(state.turns, optIdx, () => userTurn(adoptedId, blocks, ev.ownerPrefix, ev.context, ev.origin))
        return { ...state, turns: nextTurns, openBlockId: null, latestSuggestions: [], pendingSent }
      }

      // Adopt a re-asserted pending turn with the same text: after a mid-turn
      // heal, replayComplete re-asserts a sent-but-unconfirmed prompt as a
      // `pending:N` turn; the open-turn resupply (or a later replay) then
      // re-emits the real user echo. Re-key the pending turn in place instead of
      // appending a duplicate bubble. Adoption is display-only — it deliberately
      // does NOT consume pendingSent (only the replaying=true path above proves
      // durability), so the buffer still re-asserts if the next replay lacks it.
      //
      // Never a `failed` bubble (D-16a): that prompt was not delivered, so an echo of the
      // same text is the user's re-send, whose own pending bubble must take it.
      const pendIdx = state.turns.findIndex(
        (t) => t.role === 'user' && t.id.startsWith(PENDING_ID_PREFIX) && t.pending !== 'failed'
          && t.blocks.some((b) => b.kind === 'text' && b.text === text),
      )
      if (pendIdx !== -1) {
        const adoptedId = newRoleTurnId(state.turns, turnId, 'user')
        const nextTurns = replaceTurn(state.turns, pendIdx, () => userTurn(adoptedId, blocks, ev.ownerPrefix, ev.context, ev.origin))
        return { ...state, turns: nextTurns, openBlockId: null, latestSuggestions: [], pendingSent }
      }

      // Role-scoped: an ASSISTANT turn already holding this id is the agent's half of
      // a Codex turn, not a previous copy of this prompt. Upserting it would replace
      // the agent's blocks with the prompt's. See `findRoleTurnIdx`.
      const idx = findRoleTurnIdx(state.turns, turnId, 'user')
      let nextTurns: Turn[]
      if (idx === -1) {
        // Append new user turn at the TAIL. For an owner-PREFIX copy that is a
        // FABRICATED position, the third site of the shape ensureAssistantTurn reports
        // for assistant turns: a prefix belongs at the head of the window it prefixes,
        // so with content already loaded its real position is either above (making this
        // a stale boundary copy) or in a hole this page never covered. Reached by a
        // reattach's ring resupply, not by a replay — a replayReset empties `turns`
        // first, so the prefix legitimately lands on an empty transcript.
        if (ev.ownerPrefix && state.turns.length > 0) {
          clientLogger.info(`transcript.turn.fabricated type=${ev.type} turnId=${turnId}`)
        }
        nextTurns = [...state.turns, userTurn(newRoleTurnId(state.turns, turnId, 'user'), blocks, ev.ownerPrefix, ev.context, ev.origin)]
      } else {
        // Upsert: rebuild the turn (blocks + prefix mark) from the newer event, keeping
        // whichever id this user turn already holds.
        nextTurns = replaceTurn(state.turns, idx, (t) => userTurn(t.id, blocks, ev.ownerPrefix, ev.context, ev.origin))
      }
      // A new prompt sent live (from any view) ends the rewind's undo window (D-9).
      const rewind = idx === -1 && !state.replaying ? null : state.rewind
      return { ...state, turns: nextTurns, openBlockId: null, latestSuggestions: [], pendingSent, rewind }
    }

    // ── turnStart ─────────────────────────────────────────────────────────────
    case 'turnStart': {
      const { turnId } = ev
      // Role-scoped: a turnStart opens the AGENT's turn. A user turn already holding
      // this id is the prompt half of the same engine turn (Codex), not this one.
      const idx = findRoleTurnIdx(state.turns, turnId, 'assistant')
      if (idx !== -1) {
        // Idempotent — turn already exists (a fabricated one is re-anchored here, see
        // anchorTurnStart). If nothing moved and openBlockId is already null, return
        // state unchanged.
        const turns = anchorTurnStart(state.turns, idx)
        if (turns === state.turns && state.openBlockId === null) return state
        return { ...state, turns, openBlockId: null, latestSuggestions: [] }
      }
      const ordinal = ev.turnIndex ?? undefined
      return {
        ...state,
        turns: [...state.turns, { id: newRoleTurnId(state.turns, turnId, 'assistant'), role: 'assistant', blocks: [], ...(ordinal !== undefined ? { ordinal } : {}) }],
        openBlockId: null,
        latestSuggestions: [],
      }
    }

    // ── textDelta ─────────────────────────────────────────────────────────────
    case 'textDelta': {
      const { turnId, text } = ev
      const [turns, idx] = ensureAssistantTurn(state.turns, turnId, ev.type)
      const turn = turns[idx]

      // Check if the currently open block is a text block in this turn
      const openBlock = state.openBlockId
        ? turn.blocks.find((b) => b.id === state.openBlockId && b.kind === 'text')
        : undefined

      if (openBlock && openBlock.kind === 'text') {
        // Append to existing text block
        const nextTurns = replaceTurn(turns, idx, (t) => ({
          ...t,
          blocks: t.blocks.map((b) =>
            b.id === openBlock.id && b.kind === 'text'
              ? { ...b, text: b.text + text }
              : b,
          ),
        }))
        return { ...state, turns: nextTurns }
      } else {
        // Open a new text block
        const blockId = `${turn.id}:t${turn.blocks.length}`
        const newBlock: Block = { kind: 'text', id: blockId, text, ts: ev.ts }
        const nextTurns = replaceTurn(turns, idx, (t) => ({
          ...t,
          blocks: [...t.blocks, newBlock],
        }))
        return { ...state, turns: nextTurns, openBlockId: blockId }
      }
    }

    // ── thinkingDelta ─────────────────────────────────────────────────────────
    case 'thinkingDelta': {
      const { turnId, text } = ev
      const [turns, idx] = ensureAssistantTurn(state.turns, turnId, ev.type)
      const turn = turns[idx]

      // Check if the currently open block is a thinking block in this turn
      const openBlock = state.openBlockId
        ? turn.blocks.find((b) => b.id === state.openBlockId && b.kind === 'thinking')
        : undefined

      if (openBlock && openBlock.kind === 'thinking') {
        // Append to existing thinking block
        const nextTurns = replaceTurn(turns, idx, (t) => ({
          ...t,
          blocks: t.blocks.map((b) =>
            b.id === openBlock.id && b.kind === 'thinking'
              ? { ...b, text: b.text + text }
              : b,
          ),
        }))
        return { ...state, turns: nextTurns }
      } else {
        // Open a new thinking block (closes any open text block)
        const blockId = `${turn.id}:th${turn.blocks.length}`
        const newBlock: Block = { kind: 'thinking', id: blockId, text, ts: ev.ts }
        const nextTurns = replaceTurn(turns, idx, (t) => ({
          ...t,
          blocks: [...t.blocks, newBlock],
        }))
        return { ...state, turns: nextTurns, openBlockId: blockId }
      }
    }

    // ── toolCall ─────────────────────────────────────────────────────────────
    case 'toolCall': {
      const { turnId, toolId, name, toolKind, input } = ev
      const [turns, idx] = ensureAssistantTurn(state.turns, turnId, ev.type, toolId)
      const turn = turns[idx]

      // Idempotent by toolId. If turn already has this tool and openBlockId is already null, return state unchanged.
      if (turn.blocks.some((b) => b.kind === 'tool' && b.toolId === toolId)) {
        if (state.openBlockId === null && turns === state.turns) return state
        return { ...state, turns, openBlockId: null }
      }

      const newBlock: Block = { kind: 'tool', id: toolId, toolId, name, toolKind, input, ts: ev.ts }
      const nextTurns = replaceTurn(turns, idx, (t) => ({
        ...t,
        blocks: [...t.blocks, newBlock],
      }))
      const consumed = consumeOrphanResult(nextTurns, toolId, state.orphanToolResults)
      if (consumed) {
        return { ...state, turns: consumed.turns, openBlockId: null, orphanToolResults: consumed.orphan }
      }
      return { ...state, turns: nextTurns, openBlockId: null }
    }

    // ── toolResult ────────────────────────────────────────────────────────────
    case 'toolResult': {
      const { toolId, ok, payload } = ev
      // Find the tool block across all turns
      let found = false
      const nextTurns = state.turns.map((turn) => {
        const blockIdx = turn.blocks.findIndex((b) => b.kind === 'tool' && b.toolId === toolId)
        if (blockIdx === -1) return turn
        found = true
        const newBlocks = turn.blocks.map((b, i) =>
          i === blockIdx && b.kind === 'tool' ? { ...b, result: { ok, payload, ts: ev.ts } } : b,
        )
        return { ...turn, blocks: newBlocks }
      })
      if (!found) {
        // Not found on the main thread (and, per the routing block above, not in any
        // sub-thread either — an untagged toolResult only reaches here). Park it: the
        // matching toolCall may still be in flight around a reconnect/heal boundary.
        // A result still marks a message boundary, so it closes the open block: the
        // server hides a top-level signal call (hand_back) but streams its result, and
        // without this the next message's text would glue onto the previous one's.
        return {
          ...state,
          openBlockId: null,
          orphanToolResults: parkOrphanResult(state.orphanToolResults, toolId, { ok, payload, ts: ev.ts }),
        }
      }
      return { ...state, turns: nextTurns }
    }

    // ── permissionRequest ─────────────────────────────────────────────────────
    case 'permissionRequest': {
      const { permId, turnId, tool, toolKind, input, plan, alwaysAllowed, items, ruleSuggestions, sessionGrantEffective } = ev
      const [turns, idx] = ensureAssistantTurn(state.turns, turnId, ev.type, permId)
      const turn = turns[idx]

      // Idempotent by permId
      if (turn.blocks.some((b) => b.kind === 'permission' && b.permId === permId)) {
        return { ...state, turns }
      }

      const newBlock: Block = { kind: 'permission', id: permId, permId, tool, toolKind, input, plan, alwaysAllowed, items, ruleSuggestions, sessionGrantEffective, ts: ev.ts }
      const nextTurns = replaceTurn(turns, idx, (t) => ({
        ...t,
        blocks: [...t.blocks, newBlock],
      }))
      // A sub-agent's permission (spec §5.2) is ALSO mirrored into its own sub-thread —
      // the main-turn copy above is what the top-level composer resolves against; the
      // mirrored copy is what the sub-thread view renders inline. Both share `permId`,
      // so removePermissionBlock clears both on resolution.
      const subAgents = mirrorCard(state, ev.parentToolUseId, newBlock)
      return { ...state, turns: nextTurns, subAgents }
    }

    // ── permissionResolved ────────────────────────────────────────────────────
    // The server's authoritative decision. Idempotent with the optimistic
    // _resolvePermission; its real job is clearing the block that a mid-turn
    // reattach's ring resupply recreates, and clearing cards in OTHER attached
    // clients.
    case 'permissionResolved': {
      // Answered in the Claude app: clear the card AND say so, with the outcome once known.
      if (ev.via) return answeredElsewhere(state, ev.permId, ev.allowed)
      return removePermissionBlock(state, ev.permId)
    }

    // ── question ─────────────────────────────────────────────────────────────
    case 'question': {
      const { questionId, turnId, header, question, options, multiSelect, orphaned } = ev
      const [turns, idx] = ensureAssistantTurn(state.turns, turnId, ev.type, questionId)
      const turn = turns[idx]

      // Idempotent by questionId — but the server re-emits a still-pending
      // question after replayComplete. The replay copy was created live:false
      // (replaying was true); the re-emit (replaying now false) must upgrade it
      // to live:true, otherwise a question pending across a refresh/reconnect
      // renders read-only forever. Only ever flip false→true; never downgrade —
      // and never resurrect an ANSWERED block: the ring resupply on a mid-turn
      // reattach re-delivers the original question frame, which must not flip an
      // already-resolved card back into the PendingQuestionPanel.
      const existing = turn.blocks.find((b) => b.kind === 'question' && b.questionId === questionId)
      if (existing) {
        if (existing.kind === 'question' && !existing.live && existing.answered === undefined && !state.replaying) {
          const upgrade = (b: Block): Block =>
            b.kind === 'question' && b.questionId === questionId ? { ...b, live: true, orphaned: !!orphaned } : b
          const nextTurns = replaceTurn(turns, idx, (t) => ({ ...t, blocks: t.blocks.map(upgrade) }))
          // The sub-agent's mirrored copy (see the newBlock branch below) needs the
          // SAME live-upgrade — otherwise a mid-turn reattach re-emit reopens the
          // main-thread card but leaves the sub-thread's copy stuck read-only forever.
          const flipInThread = (ts: Turn[]): Turn[] => {
            let changed = false
            const next = ts.map((t) => {
              const hasIt = t.blocks.some((b) => b.kind === 'question' && b.questionId === questionId && !b.live && b.answered === undefined)
              if (!hasIt) return t
              changed = true
              return { ...t, blocks: t.blocks.map(upgrade) }
            })
            return changed ? next : ts
          }
          const subAgents = mapSubThreadTurns(state.subAgents, flipInThread)
          return { ...state, turns: nextTurns, subAgents }
        }
        return { ...state, turns }
      }

      const newBlock: Block = { kind: 'question', id: questionId, questionId, header, question, options, multiSelect, live: !state.replaying, orphaned: !!orphaned, ts: ev.ts }
      const nextTurns = replaceTurn(turns, idx, (t) => ({
        ...t,
        blocks: [...t.blocks, newBlock],
      }))
      // Mirror into the sub-thread — see the identical note on permissionRequest.
      const subAgents = mirrorCard(state, ev.parentToolUseId, newBlock)
      return { ...state, turns: nextTurns, subAgents }
    }

    // ── questionResolved ─────────────────────────────────────────────────────
    // The server's authoritative resolution (answered or dismissed — selected is
    // null when dismissed). Idempotent with the optimistic _resolveQuestion; its
    // real job is re-resolving the block that a mid-turn reattach's ring resupply
    // recreates live, and resolving cards in OTHER attached clients.
    case 'questionResolved': {
      // A daemon restart cut the question off (#2922): nobody answered, and the
      // restarted daemon re-offers it. Resolving it here would mark it answered and
      // block that re-offer's live upgrade, so the card stays exactly as it is.
      if (ev.mode === 'interrupted') return state
      const selected = ev.selected ?? []
      const next = resolveQuestionInPlace(state, ev.questionId, selected, ev.via)
      // A composer prompt sent while this question was pending is delivered by the
      // server AS the answer (chat mode) — it never echoes as a `user` turn, so
      // nothing else would consume its pendingSent entry and the next
      // replayComplete would re-assert the answer as a phantom "pending" bubble.
      // A resolution carrying that exact text proves the server consumed it.
      const pendingSent = next.pendingSent.filter((p) => !selected.includes(p.text))
      return pendingSent.length === next.pendingSent.length ? next : { ...next, pendingSent }
    }

    // ── sessionMeta ───────────────────────────────────────────────────────────
    // The SDK's LAUNCH model (system/init). It is the account default whenever the
    // session was created without an explicit pick, and it is never re-emitted
    // after a /model switch — so it seeds `model` but must not own it (see turnModel).
    case 'sessionMeta': {
      return { ...state, model: ev.model }
    }

    // ── turnModel ─────────────────────────────────────────────────────────────
    // The actual producing model for a turn (from AssistantMessage.model). A pid
    // routes it to the spawning Task's sub-thread; otherwise it stamps the
    // main-thread turn AND refreshes `model`, the live "model in use" readout —
    // the truth after a switch. Display ("only when changed") is decided at render time.
    case 'turnModel': {
      const pid = ev.parentToolUseId
      if (pid) {
        const cur = state.subAgents[pid] ?? { turns: [], openBlockId: null }
        if (cur.model === ev.model) return state
        return { ...state, subAgents: { ...state.subAgents, [pid]: { ...cur, model: ev.model } } }
      }
      // The producing model of an ASSISTANT message — never stamp it on the user turn
      // that shares the engine's turn id.
      const idx = findRoleTurnIdx(state.turns, ev.turnId, 'assistant')
      if (idx === -1) return state
      if (state.turns[idx].model === ev.model && state.model === ev.model) return state
      return {
        ...state,
        model: ev.model,
        turns: replaceTurn(state.turns, idx, (t) => ({ ...t, model: ev.model })),
      }
    }

    // ── title ─────────────────────────────────────────────────────────────────
    case 'title': {
      return { ...state, title: ev.title }
    }

    // ── status ────────────────────────────────────────────────────────────────
    case 'status': {
      return { ...state, status: { state: ev.state, count: ev.count } }
    }

    // ── turnAnchor ────────────────────────────────────────────────────────────
    case 'turnAnchor': {
      // Main thread only (the server never anchors a sub-agent turn). Role-scoped and
      // latest-first (findRoleTurnIdx), so a steered turn's anchor lands on its LAST
      // segment — the reply the fork keeps. An anchor for a turn this view does not
      // hold is dropped rather than fabricating one: a turn rebuilt later (replay,
      // older page) brings its own anchor.
      const idx = findRoleTurnIdx(state.turns, ev.turnId, 'assistant')
      if (idx === -1 || state.turns[idx].anchorUuid === ev.uuid) return state
      return { ...state, turns: replaceTurn(state.turns, idx, (t) => ({ ...t, anchorUuid: ev.uuid })) }
    }

    // ── userPromptUuid ────────────────────────────────────────────────────────
    case 'userPromptUuid': {
      // Role-scoped like turnAnchor: only the user turn it names, never an assistant turn
      // sharing the id, and never a fabricated one for a turn this view does not hold.
      const idx = findRoleTurnIdx(state.turns, ev.turnId, 'user')
      if (idx === -1 || state.turns[idx].promptUuid === ev.uuid) return state
      return { ...state, turns: replaceTurn(state.turns, idx, (t) => ({ ...t, promptUuid: ev.uuid })) }
    }

    // ── rewound / rewindUndone (D-9) ──────────────────────────────────────────
    case 'rewound': {
      // Cut the target prompt and everything after it (and the rotations anchored
      // there); the divider takes their place. The view may hold the prompt under the
      // driver's id (live, with its `promptUuid`) or under the uuid (replayed), and the
      // event names it by the id its sender held plus the uuid — so any of the turn's
      // keys may match either. A view without the turn asks for a replay, which follows
      // the server's cut chain and still records the divider marker.
      // Defined keys only: an omitted promptUuid must not match every turn without one.
      const keys = new Set([ev.toTurnId, ev.promptUuid].filter(Boolean))
      let idx = -1
      for (let i = state.turns.length - 1; i >= 0 && idx === -1; i--) {
        const t = state.turns[i]
        if (t.role === 'user' && (keys.has(t.id) || keys.has(t.engineTurnId) || keys.has(t.promptUuid))) idx = i
      }
      if (idx === -1) {
        // The marker survives replayReset and undo is keyed by session + rewindId, so
        // the miss path sets it too: the replayed (already cut) view gets the divider
        // and Undo like the view that held the turn.
        return {
          ...state, replayFor: `rewound:${ev.rewindId}`,
          rewind: { rewindId: ev.rewindId, filesRestored: ev.filesRestored },
        }
      }
      const kept = state.turns.slice(0, idx)
      const ids = new Set(kept.map((t) => t.id))
      return {
        ...state, turns: kept, openBlockId: null, latestSuggestions: [],
        rotations: state.rotations.filter((r) => r.afterTurnId === null || ids.has(r.afterTurnId)),
        rewind: { rewindId: ev.rewindId, filesRestored: ev.filesRestored },
      }
    }
    case 'rewindUndone':
      // The cut turns come back with a replay (the runtime acts on `replayFor`).
      return {
        ...state, replayFor: `rewindUndone:${ev.rewindId}`,
        rewind: state.rewind?.rewindId === ev.rewindId ? null : state.rewind,
      }
    case '_rewindExpired':
      // The server refused the undo as expired (a stale divider, e.g. across a reconnect).
      return state.rewind?.rewindId === ev.rewindId ? { ...state, rewind: null } : state

    // ── turnEnd ───────────────────────────────────────────────────────────────
    case 'turnEnd': {
      // Snapshot the latest result's usage (token footprint of the current
      // context) and cumulative cost. A turnEnd with no usage leaves the
      // previous snapshot intact.
      if (ev.usage == null) return { ...state, openBlockId: null }
      const u = ev.usage
      const usage: UsageSnapshot = {
        input: num(u.input_tokens),
        output: num(u.output_tokens),
        cacheRead: num(u.cache_read_input_tokens),
        costUsd: num(ev.costUsd),
      }
      return { ...state, openBlockId: null, usage }
    }

    // ── contextUsage ──────────────────────────────────────────────────────────
    case 'contextUsage': {
      // Exact context-window occupancy from the SDK (same data as `/context`),
      // emitted after each live turn settles AND re-emitted from the persisted record
      // on attach (server/bridge/ws.py) so a reloaded/idle session shows real remaining
      // context instead of the model-string approximation. Preferred over the `usage`-based
      // approximation for the ctx% readout — see useSessionRuntime. The transcript replay
      // itself never carries it, so it is intentionally preserved across replayReset (like
      // rotations/queue) rather than cleared.
      //
      // The same frame carries the loaded memory files (D-13). A frame without them
      // (an engine that reports none) leaves the last set alone; an empty list is a
      // real "nothing loaded" and replaces it.
      const memoryFiles = Array.isArray(ev.memoryFiles) ? ev.memoryFiles : state.memoryFiles
      const maxTokens = num(ev.maxTokens)
      if (!(maxTokens > 0)) return memoryFiles === state.memoryFiles ? state : { ...state, memoryFiles }
      return { ...state, memoryFiles, contextUsage: { usedTokens: num(ev.usedTokens), maxTokens } }
    }

    // ── mcpStatus ─────────────────────────────────────────────────────────────
    case 'mcpStatus':
      // Live MCP connection status (spec 2026-10-09). Not part of the transcript, so —
      // like contextUsage — it survives replayReset.
      return { ...state, mcpServers: Array.isArray(ev.servers) ? ev.servers : [] }

    // ── replayReset ───────────────────────────────────────────────────────────
    case 'replayReset': {
      // The server prepends this to every transcript replay (sent on each
      // attach, including reconnect re-attaches). Streamed text/thinking deltas
      // are append-only — without a reset, a second replay re-appends a full
      // copy of every assistant block (the "duplicating content" bug). Clear the
      // transcript-rebuildable state so the following replay events rebuild it
      // cleanly. Live-only state that the replay does NOT re-emit (rotations,
      // queue, banner) is preserved.
      //
      // Double-buffer: capture the currently-rendered transcript into stale* so the view
      // keeps showing it (via selectVisibleTurns) while this replay rebuilds `turns`/
      // `subAgents` from scratch — a gap-heal no longer blanks the transcript. Capture
      // ONLY when settled (replaying===false) and something is rendered: a reset arriving
      // mid-replay keeps the existing (good) stale rather than overwriting it with the
      // half-built replay, and a first/empty attach leaves stale empty so behavior is
      // identical to before this buffer existed.
      const captureStale = !state.replaying && state.turns.length > 0
      // Hold the asks on screen (see `heldAsks`) — those still held from an earlier
      // reset included. Mid-replay, the existing hold stands, like the stale buffer.
      const heldAsks = state.replaying ? state.heldAsks : openAsks(selectAskTurns(state.turns, state.heldAsks))
      return { ...state, turns: [], openBlockId: null, subAgents: {}, replaying: true, hadReset: true,
               earliestTurn: 0, totalTurns: 0, loadingOlder: false, orphanToolResults: {},
               staleTurns: captureStale ? state.turns : state.staleTurns,
               staleSubAgents: captureStale ? state.subAgents : state.staleSubAgents,
               heldAsks }
    }

    // ── replayComplete ────────────────────────────────────────────────────────
    case 'replayComplete': {
      // Re-assert any sent-but-not-yet-on-disk prompts the just-finished replay did
      // not bring back, so a reconnect that raced the transcript-file write does not
      // silently drop the user's prompt.
      //
      // Only fires after a replayReset (hadReset) — the initial attach must not
      // re-assert before the live echo arrives.
      //
      // After a replayReset, the buffer holds only unconfirmed prompts: disk-confirmed
      // ones were already consumed in the `user` case during the replay (replaying=true
      // path), so every remaining entry is genuinely absent from the just-finished
      // replay and needs re-asserting.
      //
      // The presence check is NOT redundant with the reset wipe: a prompt sent DURING
      // the replay is rendered at send time (`_trackSentPrompt`) and is also still in
      // the buffer, so re-asserting blindly would duplicate its bubble.
      let turns = state.turns
      if (state.hadReset && state.pendingSent.length > 0) {
        const onScreen = new Set(turns.filter(isPendingTurn).map((t) => t.id))
        const toAppend: Turn[] = state.pendingSent
          .filter((p) => !onScreen.has(p.id))
          .map((p) => userTurn(p.id, userTurnBlocks(p.id, p.text)))
        turns = toAppend.length ? [...turns, ...toAppend] : turns
      }
      warnIfOutOfOrder(turns, ev.earliestTurn ?? state.earliestTurn, 'replay')
      return {
        ...state,
        replaying: false,
        hadReset: false,
        turns,
        // Atomic swap: the rebuilt live content is now visible (replaying=false), so drop
        // the double-buffer — stale must never leak into the next epoch's render.
        staleTurns: EMPTY_TURNS,
        staleSubAgents: EMPTY_SUBAGENTS,
        earliestTurn: ev.earliestTurn ?? state.earliestTurn,
        totalTurns: ev.totalTurns ?? state.totalTurns,
      }
    }

    // ── _setLoadingOlder ──────────────────────────────────────────────────────
    case '_setLoadingOlder': {
      return { ...state, loadingOlder: ev.value }
    }

    // ── _prependHistory ───────────────────────────────────────────────────────
    case '_prependHistory': {
      // A heal's replayReset cleared `turns` and the replay is rebuilding them from a
      // window that may not adjoin the one this (pre-heal, in-flight) page was fetched
      // against — prepending it would splice disjoint windows with a silent hole between
      // them. Drop the page; the scroll-up that wanted it re-fetches against the fresh
      // transcript once the replay settles.
      if (state.replaying) return { ...state, loadingOlder: false }
      const olderTurns = buildTurnsFromEvents(ev.events)
      // The BOUNDARY COPY loses. The server prepends a window's owning UserMessage to any
      // page (and to the attach window) whose head lands mid-logical-turn, so the same
      // prompt id arrives once per page until the page holding its real position loads;
      // that copy is marked `ownerPrefix`. Overlapping ids are always user turns rebuilt
      // from the same UserMessage record, so replacing one wholesale — position AND
      // content — is safe; the only question is which position is real, and the mark
      // answers it outright.
      //
      // Normally the incoming older page wins: an on-screen copy that overlaps an older
      // page is that page's boundary prefix. (Keeping it pinned "Start Phase B" hours
      // after its real position was the page-boundary ordering bug, session 888ad2bf,
      // 2026-09-03.) But when the INCOMING copy is the prefix and the on-screen one is
      // not, the on-screen copy is the real position and must survive — with adjacent
      // pages that cannot happen, so #1000 shipped "older page always wins" as a
      // heuristic that was correct by construction. The mark makes the rule explicit,
      // and holds for the non-adjacent pages a heal race can splice.
      const incoming = new Map(olderTurns.map((t) => [t.id, t]))
      const superseded = new Set<string>()   // incoming ids that lose to an on-screen copy
      const kept = state.turns.filter((t) => {
        const inc = incoming.get(t.id)
        if (inc === undefined) return true
        if (inc.ownerPrefix && !t.ownerPrefix) { superseded.add(t.id); return true }
        return false
      })
      const turns = [...olderTurns.filter((t) => !superseded.has(t.id)), ...kept]
      warnIfOutOfOrder(turns, ev.earliestTurn, 'prepend')
      return { ...state, turns, earliestTurn: ev.earliestTurn, loadingOlder: false }
    }

    // ── error ─────────────────────────────────────────────────────────────────
    case 'error': {
      // Always raise the banner (the prominent, dismissable surface). When the error
      // is anchored to a turn, ALSO drop an inline block into that turn's timeline so
      // it stays visible in place and a later error can't erase it (the banner is a
      // single slot; the timeline is append-only).
      const banner = { code: ev.code, message: ev.message, resetsAt: ev.resetsAt }
      // A refused answerQuestion (QUESTION_NOT_OWNED / QUESTION_NOT_PENDING, #2206)
      // carries the questionId the bridge rejected — undo the optimistic resolve so
      // the card goes back to answerable instead of sitting under the banner looking
      // answered.
      const restored = ev.questionId ? restoreQuestionInPlace(state, ev.questionId) : state
      if (!ev.turnId) return { ...restored, error: banner }
      const [withTurn, idx] = ensureAssistantTurn(restored.turns, ev.turnId, ev.type)
      const turn = withTurn[idx]
      const errBlock: Block = {
        kind: 'error', id: `${ev.turnId}:err:${turn.blocks.length}`,
        code: ev.code, message: ev.message, resetsAt: ev.resetsAt, errorKind: ev.kind, ts: ev.ts,
      }
      const turns = replaceTurn(withTurn, idx, (t) => ({ ...t, blocks: [...t.blocks, errBlock] }))
      return { ...restored, turns, error: banner }
    }

    // ── recovering ────────────────────────────────────────────────────────────
    case 'recovering': {
      // A dropped turn is being auto-resent. Append a soft inline block; deliberately
      // do NOT raise state.error — this is self-healing, not a failure. If recovery is
      // exhausted the backend sends a real `error` event (the red give-up surface).
      const [withTurn, idx] = ensureAssistantTurn(state.turns, ev.turnId, ev.type)
      const turn = withTurn[idx]
      const block: Block = {
        kind: 'recovering', id: `${ev.turnId}:rec:${turn.blocks.length}`,
        message: ev.message, ts: ev.ts,
      }
      const turns = replaceTurn(withTurn, idx, (t) => ({ ...t, blocks: [...t.blocks, block] }))
      return { ...state, turns }
    }

    // ── notice ────────────────────────────────────────────────────────────────
    case 'notice': {
      const ts = ev.ts ?? Date.now()
      const card: Block = {
        kind: 'noticeCard', id: `${NOTICE_TURN_PREFIX}${ts}:n`,
        noticeKind: ev.kind, title: ev.title, body: ev.body,
        url: ev.url ?? null, watchId: ev.watchId ?? null, ts,
      }
      // Collapse the TRAILING run of consecutive notice-only turns older than 24h
      // (relative to this arrival) into one running count, so a long-lived drawer
      // doesn't accumulate dozens of full cards. Only the trailing run is ever
      // touched — a conversation turn in between stops the scan, so nothing is
      // reordered and no other turn's position changes.
      let trailingStart = state.turns.length
      while (trailingStart > 0 && state.turns[trailingStart - 1].id.startsWith(NOTICE_TURN_PREFIX)) trailingStart--
      let collapsedCount = 0
      const kept: Turn[] = []
      for (const t of state.turns.slice(trailingStart)) {
        const b = t.blocks[0]
        if (b?.kind === 'noticeCard' && ts - (b.ts ?? ts) > NOTICE_COLLAPSE_AGE_MS) { collapsedCount += 1; continue }
        if (b?.kind === 'noticeCollapsed' && ts - (b.ts ?? ts) > NOTICE_COLLAPSE_AGE_MS) { collapsedCount += b.count; continue }
        kept.push(t)
      }
      const collapsedTurn: Turn[] = collapsedCount > 0
        ? [{
            id: `${NOTICE_TURN_PREFIX}collapsed`, role: 'assistant',
            blocks: [{ kind: 'noticeCollapsed', id: `${NOTICE_TURN_PREFIX}collapsed:n`, count: collapsedCount, ts }],
          }]
        : []
      const newTurn: Turn = { id: `${NOTICE_TURN_PREFIX}${ts}`, role: 'assistant', blocks: [card] }
      return {
        ...state,
        turns: [...state.turns.slice(0, trailingStart), ...collapsedTurn, ...kept, newTurn],
        openBlockId: null,
      }
    }

    // ── queueUpdate ───────────────────────────────────────────────────────────
    case 'queueUpdate': {
      return { ...state, queued: ev.items }
    }

    // ── condensing ────────────────────────────────────────────────────────────
    case 'condensing': {
      return ev.active
        ? { ...state, condense: { active: true, expectedMs: ev.expectedMs ?? 12000 } }
        : { ...state, condense: null }
    }

    // ── suggestions ───────────────────────────────────────────────────────────
    case 'suggestions':
      return { ...state, latestSuggestions: ev.items }

    // ── Task sub-agent lifecycle ──────────────────────────────────────────────
    // Sourced from the CLI's task notices (spec 2026-09-11 §5.2). Each creates the
    // thread when needed; `subAgentEnded` is idempotent and never regresses a
    // terminal status — the kill sequence delivers it twice (killed, then stopped
    // with the summary), and a stray progress frame can trail the end.
    case 'subAgentStarted': {
      const cur = threadOf(state, ev.parentToolUseId)
      const task: SubThreadTask = {
        ...cur.task,
        taskId: ev.taskId, description: ev.description, agentType: ev.agentType,
        backgrounded: ev.backgrounded, depth: ev.depth,
        status: cur.task?.status ?? 'running',
        startedAt: cur.task?.startedAt ?? ev.ts,
      }
      return { ...state, subAgents: { ...state.subAgents, [ev.parentToolUseId]: { ...cur, task } } }
    }
    case 'subAgentProgress': {
      const cur = threadOf(state, ev.parentToolUseId)
      const base: SubThreadTask = cur.task ?? {
        taskId: ev.taskId, description: '', agentType: 'agent', backgrounded: false, depth: 1,
        status: 'running', startedAt: ev.ts,
      }
      const task: SubThreadTask = {
        ...base, activity: ev.activity, lastTool: ev.lastTool ?? base.lastTool ?? null,
        totalTokens: ev.totalTokens ?? base.totalTokens ?? null,
        toolUses: ev.toolUses ?? base.toolUses ?? null,
        durationMs: ev.durationMs ?? base.durationMs ?? null,
      }
      return { ...state, subAgents: { ...state.subAgents, [ev.parentToolUseId]: { ...cur, task } } }
    }
    case 'subAgentEnded': {
      const cur = threadOf(state, ev.parentToolUseId)
      const base: SubThreadTask = cur.task ?? {
        taskId: ev.taskId, description: '', agentType: 'agent', backgrounded: false, depth: 1,
        status: 'running',
      }
      const task: SubThreadTask = {
        ...base, status: ev.status, endedAt: base.endedAt ?? ev.ts,
        // `??`, not `||`: an empty-string summary (the kill-sequence's first,
        // pre-drain `ended` frame) is a real value and must not be dropped to null.
        summary: ev.summary ?? base.summary ?? null,
        totalTokens: ev.totalTokens ?? base.totalTokens ?? null,
        toolUses: ev.toolUses ?? base.toolUses ?? null,
        durationMs: ev.durationMs ?? base.durationMs ?? null,
      }
      return { ...state, subAgents: { ...state.subAgents, [ev.parentToolUseId]: { ...cur, task } } }
    }

    // ── Background shell / Monitor lifecycle (#2635) ─────────────────────────
    case 'backgroundTaskStarted': {
      const cur = state.backgroundTasks[ev.toolUseId]
      const task: BackgroundTaskState = {
        taskId: ev.taskId, description: ev.description, taskType: ev.taskType, backgrounded: ev.backgrounded,
        status: cur?.status ?? 'running', startedAt: cur?.startedAt ?? ev.ts,
        ...(cur?.endedAt != null && { endedAt: cur.endedAt }),
      }
      return { ...state, backgroundTasks: { ...state.backgroundTasks, [ev.toolUseId]: task } }
    }
    case 'backgroundTaskEnded': {
      const cur: BackgroundTaskState = state.backgroundTasks[ev.toolUseId]
        ?? { taskId: ev.taskId, description: '', taskType: 'local_bash', backgrounded: false, status: 'running' }
      if (cur.status !== 'running') return state   // the kill sequence delivers two terminal frames
      return { ...state, backgroundTasks: { ...state.backgroundTasks, [ev.toolUseId]: { ...cur, status: ev.status, endedAt: ev.ts } } }
    }

    // ── Local synthetic actions ────────────────────────────────────────────────

    case '_resolvePermission': {
      // Optimistic local clear on a confirmed decision send — see removePermissionBlock.
      // Look the block up BEFORE clearing: the echo names the request the card showed.
      const block = ev.decision ? findPermissionBlock(state, ev.permId) : null
      const cleared = removePermissionBlock(state, ev.permId)
      if (!block || !ev.decision) return cleared
      return appendNotice(cleared, permissionDecisionText(block, ev.decision))
    }

    case '_rotation': {
      // Anchor the rotation to the last turn present right now, so the
      // transcript can render it inline at the chronologically correct spot.
      const afterTurnId = state.turns.length > 0 ? state.turns[state.turns.length - 1].id : null
      const marker: RotationMarker = { from: ev.from, to: ev.to, reason: ev.reason, afterTurnId }
      return { ...state, rotations: [...state.rotations, marker] }
    }

    case '_releaseHeldAsks':
      return state.heldAsks.length === 0 ? state : { ...state, heldAsks: [] }

    case '_resolveQuestion': {
      // Optimistic local resolve on a confirmed answer send — see resolveQuestionInPlace
      // for why the block resolves inline rather than echoing a tail user bubble.
      return resolveQuestionInPlace(state, ev.questionId, ev.selected ?? [])
    }

    case '_notice':
      return appendNotice(state, ev.text)

    case '_clearError': {
      // Dismiss a surfaced banner (e.g. the transient "answer queued" notice
      // once a buffered answer has been resent). Ref-stable when already clear.
      return state.error ? { ...state, error: null } : state
    }

    case '_seedUserPrompt': {
      // Idempotent: never seed twice (guards React StrictMode double-invoke).
      if (findTurnIdx(state.turns, OPTIMISTIC_USER_ID) !== -1) return state
      const block: Block = { kind: 'text', id: `${OPTIMISTIC_USER_ID}:u`, text: ev.text }
      return {
        ...state,
        turns: [...state.turns, userTurn(OPTIMISTIC_USER_ID, [block])],
        openBlockId: null,
      }
    }

    case '_trackSentPrompt': {
      const MAX = 20
      const entry = { id: `${PENDING_ID_PREFIX}${state.pendingSentSeq}`, text: ev.text }
      const next = [...state.pendingSent, entry]
      const capped = next.length > MAX ? next.slice(next.length - MAX) : next
      // Render the prompt AT SEND TIME, not just when a reconnect re-asserts it. The
      // turn is retired by the `user` case's pending-adoption path, which re-keys it in
      // place to the server's real turnId — so this never doubles up with the echo.
      const turn: Turn = {
        ...userTurn(entry.id, userTurnBlocks(entry.id, ev.text)),
        pending: ev.stage ?? 'sent',
      }
      return {
        ...state,
        turns: [...state.turns, turn],
        pendingSent: capped,
        pendingSentSeq: state.pendingSentSeq + 1,
        // Retire the banner: it always describes a turn that has already ended, and
        // several of its messages (the interrupted-mid-tool one especially) literally
        // tell the user to send another message. Sending is the acknowledgement. The
        // inline `error` block stays in the transcript, so nothing is lost, and a
        // condition that still holds raises a fresh error on this turn.
        error: null,
        // Sending ends the rewind's undo window (D-9).
        rewind: null,
      }
    }

    case '_promptStage': {
      // Advance the OLDEST un-echoed prompt: acks are FIFO on one socket, so the first
      // still-pending bubble is the one this ack belongs to. Monotonic — a late
      // `received` must never demote a bubble that already reached `delivered`.
      const idx = state.turns.findIndex((t) => isPendingTurn(t) && t.pending !== undefined
        && advancesStage(t.pending, ev.stage))
      if (idx === -1) return state
      const turns = replaceTurn(state.turns, idx, (t) => ({ ...t, pending: ev.stage }))
      if (ev.stage !== 'failed') return { ...state, turns }
      // `failed` is terminal — not delivered, never retried (a refused app command, a
      // session that could not be woken) — so hand the text back to the composer.
      // It also leaves the re-assert buffer: it is not on its way, so neither a replay
      // drain nor `replayComplete` may match or resurrect it (a re-send of the same text
      // is a new entry).
      const failedId = state.turns[idx].id
      const sent = state.pendingSent.find((p) => p.id === failedId)
      if (!sent) return { ...state, turns }
      return {
        ...state, turns,
        pendingSent: state.pendingSent.filter((p) => p.id !== failedId),
        returnedPrompt: { text: sent.text },
      }
    }

    case '_promptStalled': {
      // The ack watchdog fired. Mark every prompt we put ON THE WIRE and heard nothing
      // about — `canStall` excludes both the already-acked stages and a prompt we know
      // is held in this browser, so a stall can never contradict a better-informed
      // stage. A no-op (identical state reference) when nothing is actually stuck,
      // which is the common case: the timer fires unconditionally after each send.
      let changed = false
      const turns = state.turns.map((t) => {
        if (!isPendingTurn(t) || t.pending === undefined || !canStall(t.pending)) return t
        changed = true
        return { ...t, pending: 'stalled' as PromptStage }
      })
      return changed ? { ...state, turns } : state
    }

    case '_promptHeld': {
      // The server refused this prompt (deploy drain / no driver) and the socket put it
      // BACK in the browser's hold queue to retry on the next flush. So the prompt is
      // not lost and must stay in the re-assert buffer — only its stage moves, and
      // backwards, which is why this bypasses the monotonic `advancesStage` gate.
      const idx = state.turns.findIndex((t) => isPendingTurn(t) && t.pending !== undefined
        && t.blocks.some((b) => b.kind === 'text' && b.text === ev.text))
      if (idx === -1) return state
      return {
        ...state,
        turns: replaceTurn(state.turns, idx, (t) => ({ ...t, pending: 'buffered' as PromptStage })),
      }
    }

    case '_clear': {
      const id = 'notice:clear'
      return {
        ...initialTranscript,
        replaying: false,
        turns: [{ id, role: 'assistant', blocks: [{ kind: 'notice', id: `${id}:n`, text: ev.text }] }],
      }
    }

    default:
      return state
  }
}

/**
 * Fold a window of replayed events into a fresh transcript and return just its
 * turns. Reuses transcriptReducer so history paging never grows a second
 * turn-builder (single source of truth for event→Turn translation).
 */
export function buildTurnsFromEvents(events: SessionEvent[]): Turn[] {
  const seeded: TranscriptState = { ...initialTranscript, replaying: true }
  const final = events.reduce(transcriptReducer, seeded)
  return final.turns
}
