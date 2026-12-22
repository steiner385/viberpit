export type AccountStatus = 'ok' | 'limited' | 'needs-relogin' | 'needs-reauth' | 'org-denied' | 'not-max' | 'unknown'

export interface ReauthState {
  state: 'idle' | 'running' | 'cancelling' | 'success' | 'error' | 'timeout' | 'awaiting_code'
  /** A machine-readable reason for an `error`, e.g. `browser_login_wrong_account` (the
   *  Remote Control claude.ai sign-in came back as another claude.ai account; nothing
   *  was saved and `message` names both e-mails). */
  code?: string | null
  message?: string | null
  account?: string | null   // the account/slot this operation targets (scopes per-account status)
  startedAt?: number | null
  authUrl?: string | null
}

/** One metered allowance on one account.
 *
 *  A provider reports the windows it ACTUALLY meters — Anthropic sends a session
 *  (5-hour) and a weekly (7-day) window; Copilot sends one premium-request
 *  window. It used to send that single number twice, under two labels, because
 *  the wire shape had two fixed fields. Render the list, never a fixed pair. */
export interface UsageWindow {
  /** Stable machine key: 'session' | 'weekly' | 'premium' | … */
  key: string
  /** Human label the provider chose for this window, e.g. 'premium-req'. */
  label: string
  pct: number        // 0–100
  resetsAt: string | null  // ISO timestamp, or null when no window is active
  durationSeconds?: number | null
  /** 'account' (meters everything) or 'model' (meters `appliesToModels` only). */
  scope?: string
  appliesToModels?: string[]
}

/** How much a snapshot's windows can be trusted. Anything other than 'available'
 *  means the read failed — the windows array is then EMPTY rather than holding a
 *  fabricated 0%. */
// Mirrors `quota.AVAILABILITIES` in src/viberpit/quota.py — keep the two in step.
// 'unsupported' means the credential/provider boundary cannot report quota at
// all (an OpenAI account; an Anthropic account whose only live credential is a
// narrow-scope setup-token). It is a PERMANENT answer, unlike 'unknown', which
// is a read that failed and may succeed next time.
export type UsageAvailability = 'available' | 'unknown' | 'auth_error' | 'unsupported'

export interface AccountUsage {
  provider: string
  fetchedAt: string | null
  availability: UsageAvailability
  /** WHY the read is not 'available', when the server knows — a `quota.REASON_*`
   *  code such as 'setup_token_scope'. Absent/null on an available read and on
   *  older payloads. `usageUnavailableReason` words it. */
  reason?: string | null
  windows: UsageWindow[]
  // Whether the PROVIDER has extra usage enabled — read-only, set in the
  // Anthropic console. Distinct from `allowExtraUsage` below, which is this
  // app's opt-in. Optional: older payloads predate the field.
  extraUsageEnabled?: boolean
  // Set when the fresh fetch (local cache, then the daemon RPC) failed and
  // this reading is the last-known ledger value served as a fallback instead
  // of "unavailable" — the ISO fetch time of THAT reading, so the UI can label
  // it. `null` when the value came from a fresh read.
  staleAsOf: string | null
}

export interface LiveSessionCounts {
  active: number
  idle: number
}

/** How the HUMAN proves who they are when enrolling/repairing an account. */
export type UserAuthMode = 'claude_oauth' | 'github_device' | 'chatgpt_device'

/** How a RUNNER is handed the credential for a launch. */
export type RunnerAuthMode = 'config_dir' | 'copilot_proxy' | 'chatgpt_external_tokens'

/** What the edge may say about the Codex credential authority itself.
 *  Mirrors `server/codex/auth_types.py:AuthorityHealth.to_wire`; never carries a
 *  token or a native account id. `null` on an account row means the edge has no
 *  authority configured (or the probe failed) — NOT that it is down. */
export interface CodexAuthorityHealth {
  reachable: boolean
  protocolVersion?: number
  /** Revision of the authorization projection in force, or null when none. */
  syncRevision?: number | null
  syncExpiresInS?: number | null
  /** Number of account credential slots held by the authority. */
  accounts?: number
  detail?: string | null
}

/** The OpenAI-only block on an account row (`server/api/accounts.py:_codex_details`).
 *  Absent for every other provider. */
export interface CodexAccountInfo {
  authority: CodexAuthorityHealth | null
  /** Premium/plan quota, in the SAME window shape every provider uses — read it
   *  through `@/lib/usageWindows`, never by reaching for a named window. */
  quota: AccountUsage | null
  /** Live Codex runner processes currently holding this account's credential. */
  activeRunners: number
  /** Why the account is degraded (e.g. authority unreachable); null when healthy. */
  degradedReason: string | null
}

export interface Account {
  name: string
  status: AccountStatus
  /** 'unknown' when the account is not in the accounts.json manifest — the API
   *  says so rather than defaulting to 'anthropic' and offering the wrong
   *  recovery action. */
  provider?: 'anthropic' | 'copilot' | 'openai' | 'unknown'
  /** Which agent this account can launch. Absent on a pre-Codex payload and for
   *  an account missing from the manifest; treat absent as 'claude_code' via
   *  `accountEngine()` rather than re-deriving the rule per call site. */
  engine?: AgentEngine | null
  /** Enrolment/repair flow to offer: 'chatgpt_device' renders a device-code
   *  panel, 'claude_oauth' the browser flow. */
  userAuthMode?: UserAuthMode | null
  runnerAuthMode?: RunnerAuthMode | null
  /** WHO holds the credential (e.g. 'codex_authority'); never the credential. */
  credentialAuthority?: string | null
  /** Present only for OpenAI accounts. */
  codex?: CodexAccountInfo | null
  usage: AccountUsage | null
  nickname?: string | null
  weeklyReservePct?: number | null
  /** The reserve this account is judged by (spec 2026-09-20 D4): its override,
   *  else the push level's. Percent of the weekly allowance KEPT BACK; the
   *  ceiling is `100 − effectiveReservePct`. Null on single-account echoes. */
  effectiveReservePct?: number | null
  /** The push level's own reserve, for labelling a blank override. */
  pushLevelReservePct?: number | null
  // Opt-in to spending paid extra-usage credits on this account once it is at
  // its ceiling. Absent means off — spending is never a silent default.
  allowExtraUsage?: boolean
  liveSessions: LiveSessionCounts
  rank: number | null
  rankReason: string | null
  accountDefaults?: AccountDefaults | null
  // Absent (older payloads) is treated as enabled. A disabled account is kept
  // intact but blocked everywhere in selection until re-enabled.
  enabled?: boolean
  /** Can the account's claude.ai browser login back Remote Control? `null`/absent
   *  for an account with no claude.ai login (Copilot, OpenAI) or an older payload. */
  remoteControlLogin?: RemoteControlLogin | null
}

/** `accounts.slot_status` on the server: metadata about the browser-login slot only. */
export type RemoteControlLogin = 'ok' | 'login_needed' | 'missing'

/**
 * What kind of work a session is, decided server-side from the automation
 * registry (`server/automations/base.py:WORK_CLASSES`). `development` is new
 * work the operator steers — every human session plus backlog and SDLC
 * sessions; `maintenance` is ViberPit's own housekeeping (pm map, pm classify,
 * pr-doctor, control-band diagnoses), which the sessions list keeps in its
 * Background scope until one needs a human.
 */
export type WorkClass = 'development' | 'maintenance'

export type SessionStatus =
  | 'idle'
  | 'in_progress'
  | 'condensing'
  // Emitted by server/sessions/status.py (MID_TURN_STATUSES) but missing here until
  // statusTier's PRESENTATION was typed against this union — the drift ran both ways.
  | 'retrying'
  | 'waiting_input'
  | 'waiting_question'
  // The session's own hand_back (or a closing prose question) — it wants the user, but
  // there is NO card to tap. Distinct from waiting_question since #2321: sharing that
  // status put "Answer needed" on sessions with nothing to answer.
  | 'handed_back'
  | 'ready_review'
  | 'done'
  | 'complete'
  | 'waiting_external'
  | 'needs_attention'
  | 'limited'
  | 'ended'
  | 'queued'
  | 'pending_approval'

export type AgentEngine = 'claude_code' | 'codex'

/** The engine the launch UI defaults to, and what an absent `engine` means.
 *
 *  Upgrade safety: every account and every session that predates the engine
 *  registry is Claude Code, and the server applies the same rule
 *  (`server/api/accounts.py:_account_response`). Named once so no picker,
 *  filter or badge re-spells `?? 'claude_code'` and later drifts. */
export const DEFAULT_AGENT_ENGINE: AgentEngine = 'claude_code'

/** Every engine, in the order the Agent selector offers them. */
export const AGENT_ENGINES: readonly AgentEngine[] = ['claude_code', 'codex']

/** Display names for the Agent selector — the ONE place an engine is spelled
 *  for a human, so a card, a filter and a dropdown cannot disagree. */
export const AGENT_ENGINE_LABELS: Record<AgentEngine, string> = {
  claude_code: 'Claude Code',
  codex: 'Codex',
}

export function isAgentEngine(value: unknown): value is AgentEngine {
  return typeof value === 'string' && (AGENT_ENGINES as readonly string[]).includes(value)
}

/** The engine an account can launch; absent/unknown ⇒ Claude Code. */
export function accountEngine(account: Pick<Account, 'engine'>): AgentEngine {
  return isAgentEngine(account.engine) ? account.engine : DEFAULT_AGENT_ENGINE
}

/**
 * One engine's optional control surfaces, as `/api/config` reports them
 * (`server/sessions/engine.py:capabilities_to_wire`). The plan is explicit that
 * CAPABILITIES — not `if (engine === 'codex')` — decide which controls render,
 * so this is the shape every conditional reads from.
 */
export interface AgentCapabilities {
  models: boolean
  reasoningEffort: boolean
  steer: boolean
  interrupt: boolean
  approvals: boolean
  questions: boolean
  fork: boolean
  adopt: boolean
  selfModelSwitch: boolean
  subagents: boolean
  attachments: boolean
  accountRotation: boolean
  accountSwitchNewThread: boolean
  /** Rewind to here (D-9): `server/sessions/engine.py:rewind_supported` — the engine
   *  declares it AND `VIBERPIT_REWIND_ENABLED` is on. False hides every rewind control. */
  rewind: boolean
  /** Live CLI flag settings (D-14): `server/sessions/engine.py:flag_settings_supported`
   *  — the engine declares it AND `VIBERPIT_FLAG_SETTINGS_ENABLED` is on. It is what
   *  lets fast mode and a live effort change reach a running Claude session. */
  flagSettings: boolean
  /** Move to another fleet host (D-17): `server/sessions/engine.py:move_supported` — the
   *  engine declares it AND `VIBERPIT_SESSION_MOVE_ENABLED` is on. False for Codex, whose
   *  history stays on its host. */
  crossHostTransfer: boolean
  /** The opt-in sandbox (D-23): `server/sessions/engine.py` — Claude only, AND
   *  `VIBERPIT_SANDBOX_ENABLED` is on. Absent from an older edge: off, never assumed —
   *  unlike the other keys, the controls it gates would call an endpoint that is not there. */
  sandbox?: boolean
}

/**
 * What this deployment may currently offer for one engine (`GET /api/config`).
 *
 * `available` is aggregated over the ENABLED fleet hosts: one compatible runner
 * is enough, because dispatch ranks and fails over across the rest.
 * `unavailableReasons` is keyed by host name, so "Codex is greyed out" can be
 * answered without opening Settings › Fleet.
 */
export interface EngineOffer {
  engine: AgentEngine
  available: boolean
  /** Enabled hosts that could run this engine right now. */
  hosts: string[]
  /** Why each OTHER host could not, keyed by host name. Meaningful only while
   *  `blockedReason` is null — when the edge itself blocks the engine, no runner
   *  is at fault and this is `{}`. */
  unavailableReasons: Record<string, string>
  /**
   * An EDGE-side blocker no runner could fix (currently only
   * `authority_unconfigured`: no ChatGPT credential authority, so even a capable
   * runner would produce a session that cannot log in). Null otherwise.
   */
  blockedReason?: string | null
  capabilities: AgentCapabilities
}

/**
 * Statuses a session holds BEFORE its driver exists — parked at the launch-time
 * model gate, or waiting for a capacity slot. No runtime slot, no transcript yet;
 * a WS attach in this state is read-only. Mirrors the server's pre-spawn shapes
 * (`_hold_for_approval` / `_enqueue_session`), which both defer the initial prompt
 * until a LIVE attach — so a view open across the transition must re-attach.
 */
export const PRE_SPAWN_STATUSES: ReadonlySet<SessionStatus> = new Set<SessionStatus>([
  'pending_approval',
  'queued',
])

export function isPreSpawnStatus(status: string | null | undefined): boolean {
  return !!status && PRE_SPAWN_STATUSES.has(status as SessionStatus)
}

/** A session's snooze overlay (`sessions.snooze`): out of sight until `until`,
 *  or until woken by hand when `until` is null. `by` says who snoozed it — the
 *  user, or the session itself through its `snooze` tool. */
export interface SessionSnooze {
  /** ISO instant the snooze was set. */
  at: string
  /** ISO wake instant; null = until someone wakes it. */
  until: string | null
  reason: string | null
  by: 'user' | 'session'
}

/** `GET /api/sessions/attention`: the needs-you summary the Sessions badge and the
 *  Android widget share, computed server-side (`server/sessions/triage.py`) by the
 *  same rule as `needsYouCount` — `triage-parity.json` locks the two copies. Counts
 *  over the foreground sessions, and the one session id only when exactly one needs you. */
export interface SessionAttention {
  needsYou: number
  working: number
  waiting: number
  onlyNeedsYouSessionId: string | null
}

/** True while a session is snoozed — THE predicate the list partition and every
 *  "needs you" count read, so a snoozed session never nags. */
export function isSnoozed(session: { snooze?: SessionSnooze | null }): boolean {
  return session.snooze != null
}

// ---------------------------------------------------------------------------
// Session-status vocabularies — the single home for "which statuses count as X"
// (constitution VI). These used to live as three independent inline Sets in
// statusTier.ts, the deleted AutomationsTab.tsx and SessionList.tsx, which drifted;
// they are DISTINCT concepts (a session can be terminal-for-liveness without
// being bulk-archivable), so they stay separate named sets — but co-located here
// beside PRE_SPAWN_STATUSES so every classification has ONE definition.
//
// 'archived' is a real backend lifecycle status but is deliberately NOT in the
// SessionStatus union (it never arrives on a live session payload), so the sets
// that include it are typed ReadonlySet<string> rather than <SessionStatus>.
// ---------------------------------------------------------------------------

/**
 * Terminal statuses: a session in one of these is truthfully finished WITHOUT a
 * live daemon, so host liveness never demotes it (statusTier.ts). A "Working…"
 * pulse or an "Unreachable" pill over a genuinely-complete session would both be
 * lies — see the liveness demotion in statusPresentation().
 */
export const TERMINAL_STATUSES: ReadonlySet<string> = new Set(['complete', 'ended', 'archived'])

/**
 * Inactive statuses: the session is no longer live ('ended' — process gone;
 * 'archived' — cwd moved out, kept for review). Mirrors the backend's
 * INACTIVE_SESSION_STATUSES (server/db/models.py); used to route a click to the
 * review vs. open handler and to count "active" sessions.
 */
export const INACTIVE_SESSION_STATUSES: ReadonlySet<string> = new Set(['ended', 'archived'])

/**
 * Archivable statuses: a finished session the bulk "Archive complete" action may
 * sweep — exactly the Complete group (statusTier.ts), i.e. TERMINAL minus the
 * already-'archived'. Deliberately EXCLUDES 'done': that is the turn ending with
 * the agent waiting on the user (the "Your turn" group), and one click used to
 * archive every such session mid-conversation.
 */
export const ARCHIVABLE_STATUSES: ReadonlySet<SessionStatus> = new Set<SessionStatus>([
  'complete', 'ended',
])

/** A sub-agent (Task/Agent call) summary, nested under its session in the list. */
export interface SubAgentSummary {
  agentId: string            // the spawning Task tool-use id (= key into reducer state.subAgents)
  parentAgentId: string | null
  agentType: string
  description: string
  status: 'running' | 'done' | 'failed'
}

/** One open background task behind a "Waiting…" session — a backgrounded Bash shell, a
 *  Monitor, a Codex background terminal — from the server's transcript snapshot. Mirrors
 *  `background_work_snapshot` (server/sessions/background_tasks.py). Background AGENTS
 *  are excluded: `subAgents` owns them. `kind` is the server's OpenBgTask.kind
 *  ('monitor' | 'task' | 'terminal'); `name` the launching tool. */
export interface BackgroundWorkItem { toolUseId: string; kind: string; name: string; description: string; startedAt: string | null }
export interface BackgroundWork { items: BackgroundWorkItem[]; wakeup: boolean; wakeupAt: string | null }

/** A queued session's typed start failure (server/sessions/spawn_failure.py, #947). */
export interface SpawnFailure {
  /** network | start_timeout | auth | rate_limited | sandbox_refused | obsolete | start_error */
  reason: string
  /** Whether one more try could plausibly succeed (the drain re-enqueues those once). */
  transient: boolean
  attempt: number
  requeued: boolean
  message: string
}

/** A hold whose waiter died with the daemon (spec 002 FR-406, #947): what the agent
 *  was waiting on, so the user can see it and have the agent ask again. `content` is
 *  per kind — permission / plan → `{ tool, input, items?, turnId, permId, truncated? }`
 *  (plan = tool `ExitPlanMode`, `input.plan` the plan markdown); question →
 *  `{ questions: [{ questionId, header, question, options, multiSelect }], turnId }`.
 *  Untrusted text, never markup. The server never decides it (FR-306). */
export interface LostHold {
  kind: 'permission' | 'question' | 'plan' | string
  content: Record<string, unknown>
  createdAt?: string | null
  holdId?: string
}

export interface Session {
  id: string
  name: string
  accountName: string
  engine: AgentEngine
  engineSessionId: string | null
  /** Engine-native reasoning choice; null means the model default. */
  reasoningEffort?: string | null
  /** GitHub nameWithOwner ("owner/name") this session works on, or null for a scratch session. */
  repo?: string | null
  /** Git branch the session's worktree is on; null when unknown. */
  branch?: string | null
  /** Absolute worktree path the session runs in; null when unknown. */
  cwd?: string | null
  /** Fleet host that ran this session. Null for sessions created before the fleet
   *  existed, and for deployments whose endpoint is not in the host registry. */
  host?: string | null
  /** The host a "Move to host…" saga is carrying this session to (D-17), set only while
   *  it runs — and, after a `failed` move, until the edge's reconcile settles it. Drives
   *  the "Moving to <host>…" chip; per-session actions answer 409 `SESSION_MOVING`. */
  movingTo?: string | null
  /** Source host of the last completed move, or null. */
  movedFrom?: string | null
  /** ISO UTC time of the last completed move, or null. */
  movedAt?: string | null
  /** Where the session's GUI renders: 'native' = the runner host's real desktop,
   *  'virtual' = a pooled Xvfb display. Null for pre-feature rows (read as virtual). */
  displayMode?: 'native' | 'virtual' | 'remote' | null
  /** The fleet host whose desktop a `remote` session's windows open on; null otherwise. */
  displayTargetHost?: string | null
  /** Why a would-be-native session went virtual (desktop locked / logged out / not
   *  configured); null when no fallback happened. */
  displayFallbackReason?: string | null
  status: SessionStatus
  createdAt: string
  /** Last-activity time. May be null/absent for a session with no recorded
   *  activity — guard with isValidTimestamp() before formatting. */
  updatedAt?: string | null
  /** True when a turn finished since the calling viewer last looked at this
   *  session (per-viewer read state, D-10). Absent means read: the server only
   *  tracks sessions the viewer has opened. */
  unread?: boolean
  detached?: boolean
  nameIsAuto?: boolean
  /** Sub-agents spawned in this session, for hierarchical drill-down (empty when none). */
  subAgents?: SubAgentSummary[]
  /** Open background work (shells / Monitors / terminals / armed wakeup) — what "Waiting…" waits on (#2635). */
  backgroundWork?: BackgroundWork | null
  /** True when the user has pinned the account (disables auto-rotation). */
  accountPinned?: boolean
  /** Current model alias/id for the session; null = account default. */
  model?: string | null
  /** True while a "switch after this turn" model change waits for the in-flight turn to end. */
  modelPending?: boolean
  /** Model id (alias or full id) parked pending human approval; null/absent = no hold. */
  pendingModel?: string | null
  /** The requester's stated reason for pendingModel — a session's own words, or null. */
  pendingModelReason?: string | null
  /** Identity that requested pendingModel; "session:self" when the session asked. */
  pendingModelRequestedBy?: string | null
  /** Cached next-prompt suggestions for a live session (empty when none/detached). */
  latestSuggestions?: string[]
  /** One-line LLM status summary of what the session is doing now (empty when none). */
  summary?: string
  /** Active /goal condition for this session; null/absent = no goal. */
  activeGoal?: string | null
  /** The reckoned goal autopilot drives toward (effective_goal resolver). */
  effectiveGoal?: string | null
  /** Where the reckoned goal came from: "explicit" | "inferred" | "initial_prompt". */
  goalSource?: string | null
  /** Per-session autopilot opt-out; true = pinned to manual, false/absent = governed. */
  autopilotPaused?: boolean
  /** Per-session PR auto-fix opt-out (D-14): true = PR Doctor leaves this session's
   *  PRs alone (manual fixes still run). `POST /sessions/{id}/pr-autofix {enabled}`. */
  prAutofixPaused?: boolean
  /** Per-session veto of the restart auto-resume (spec 002 FR-306): true = a daemon
   *  restart leaves this session on its interrupted banner. `PATCH /sessions/{id}
   *  {autoResumeOptOut}`. */
  autoResumeOptOut?: boolean
  /** The sandbox (D-23): what this session asked for and where it stands. `off` also
   *  covers Codex, the assistant and the kill switch. A session whose sandbox failed is
   *  held (`needs_attention`, `pausedReason: "sandbox_failed"`). Absent from an older
   *  server: treated as off. */
  sandbox?: SessionSandbox | null
  /** Remote Control: whether this session also shows in the Claude apps (claude.ai web,
   *  desktop, mobile) — the EFFECTIVE value, the override else the Settings default. */
  remoteControl?: boolean
  /** What is actually true: `on` only once a bridge answered with its link;
   *  `connecting` while effectively on without one (the enable is in flight, or the
   *  session waits to reopen on the account's claude.ai login); `off`; `unavailable`.
   *  Absent from an older server. */
  remoteControlState?: 'on' | 'connecting' | 'standby' | 'off' | 'unavailable'
  /** The session's own choice; null = following the Settings default
   *  (`remoteControlDefault`). `POST /sessions/{id}/remote-control {enabled}` sets it. */
  remoteControlOverride?: boolean | null
  /** The Claude-app link the last enable answered; null while off or not yet connected. */
  remoteControlUrl?: string | null
  /** Whether Remote Control applies at all: Claude engine, a claude.ai account (not
   *  Copilot), not the assistant drawer, and the server's kill switch on. The rail's
   *  controls show only when true; absent (an older server) reads as false. */
  remoteControlAvailable?: boolean
  /** Why an available session still can't open a bridge: `login_needed` (the account has
   *  no usable claude.ai login, so the session runs on its inference-only setup-token),
   *  `login_busy` (the login is pinned by another live session), `runner` (a session
   *  runner), or the CLI's own refusal (`login_rejected`: claude.ai
   *  rejected the login; `refused`: anything else). `remoteControl` is false while set.
   *  Null/absent = nothing known. */
  remoteControlUnavailableReason?: string | null
  /** Fast mode (D-14): the session's stored choice. Off unless set. */
  fastMode?: boolean
  /** Whether fast mode can be on right now — the CLI listed the session's current
   *  model as fast-capable. The ⚡ toggle and `/fast` show only when true. */
  fastModeAvailable?: boolean
  /** The CLI's LIVE fast-mode state: `cooldown` = a fast-mode 429 dropped it to standard
   *  speed for ~10 min. Null/absent until the CLI has reported. `fastMode` is the choice. */
  fastModeState?: 'on' | 'off' | 'cooldown' | null
  /** Why the CLI disabled fast mode (`out_of_credits`, `org_level_disabled` …), or null. */
  fastModeDisabledReason?: string | null
  /** Output style (D-16a): the effective name — the CLI's live reading, else the stored
   *  choice — or null while not known yet. `POST /sessions/{id}/output-style {style}`. */
  outputStyle?: string | null
  /** The styles this session's CLI lists, in its order (built-ins, user, project and
   *  `plugin:Name`). `[]` = none to offer (Codex, the assistant drawer, not reported
   *  yet): the `+` menu's Style submenu is hidden. */
  availableOutputStyles?: string[]
  /** The effort levels the session's current model accepts (the CLI's
   *  `supportedEffortLevels`). `[]` = the model has none (picker hidden); null/absent =
   *  not reported yet. */
  supportedEffortLevels?: string[] | null
  /** ISO instant until which autopilot is deferring because the user is steering this
   *  session; null/absent = not deferring. The card counts down locally from this. */
  autopilotCooldownUntil?: string | null
  /** Sticky auto-archive opt-out reason (e.g. "manual-unarchive"); set when a human
   *  unarchived the session, so autopilot never auto-archives it again. Null/absent = eligible. */
  autoArchiveOptOut?: string | null
  /** Snooze overlay (not a status): held out of the live list and every "needs you"
   *  count until `until` (or until woken). Null/absent = not snoozed.
   *  `POST|DELETE /sessions/{id}/snooze`. */
  snooze?: SessionSnooze | null
  /** Automation that has acted on this human-created session (e.g. "autopilot").
   *  Distinct from origin (spawned-by). Drives the violet provenance badge. */
  assistedBy?: string | null
  /** Row-write timestamp used to order poll vs. WS updates; bumped on every status persist.
   *  Distinct from updatedAt (freshness). */
  revAt?: string | null
  /** The PRs authored from this session's branches. */
  prs: PullRequestInfo[]
  /** True when the session was created without a verified usage read (optimistic pick). */
  usageUnverified?: boolean
  /** Issue #434: the session's in-flight turn was dropped by a daemon wedge/restart (it
   *  came back idle via rehydrate). The dashboard labels it "re-send to resume". Transient. */
  interruptedByRestart?: boolean
  /** Derived at the edge from the owning host's heartbeat (spec 002 FR-103).
   *  Absent/`fresh` ⇒ no demotion. `unknown` ⇒ the heartbeat snapshot could not be
   *  read (DB down at the edge) — visibly degraded, never silently fresh (NFR-5). */
  liveness?: 'fresh' | 'stale' | 'unreachable' | 'dead' | 'unknown'
  /** ISO8601 of the owning host's last confirmed heartbeat, or null (in-process
   *  sessions and hosts with no heartbeat row). */
  lastConfirmedAliveAt?: string | null
  /** Server-computed: this session was interrupted mid-work by a restart and can be resumed. */
  resumable?: boolean
  /** Pre-restart status when a daemon restart interrupted this session; drives the
   *  orphaned-ask notice. Sent by server/api/sessions.py:_record_to_dict (the browser
   *  serializer — server/sessions/types.py:to_dict is the daemon→edge RPC one). */
  interruptedFromStatus?: string | null
  /** The hold a daemon restart orphaned, with its content (FR-406). Set beside
   *  `interruptedFromStatus`; when present the banner shows WHAT was pending, not just
   *  that something was. Null/absent = no hold content survived (the notice fallback). */
  lostHold?: LostHold | null
  /** Why a finished session produced no PR — the mark_no_pr/marker token on a
   *  'complete' session, or the queue drainer's "obsolete: PR #N merged before start"
   *  on a queued session ended without ever spawning. Null/absent = no resolution. */
  prResolution?: string | null
  /** Where prResolution came from: "tool" | "marker" | "queue-drain". */
  prResolutionSource?: string | null
  /** Why the queue drain ended this session before it ever started (#947) —
   *  server/sessions/spawn_failure.py. Null/absent = it started (or is still queued). */
  lastSpawnFailure?: SpawnFailure | null
  /** The one sentence the session passed to `hand_back(reason)` — WHAT it needs from
   *  the user (#2321). Meaningful while `status === 'handed_back'`, and ALSO beside a
   *  busy status (#2647): a hand_back made mid-turn is written the moment it is read,
   *  while the session is still working, and the next turn's first write clears it.
   *  The server clears it on every other status, but a card must still gate on the
   *  status, exactly as prResolution does. Null/absent = handed back silently. */
  handBackReason?: string | null
  /** The suspected-complete overlay on a handed-back session: the completion bar's
   *  reason ("PR #N open with auto-merge armed") when the hand-back asked for nothing
   *  and a merged/armed PR says the objective is met. Same gate as handBackReason —
   *  only meaningful while `status === 'handed_back'`. The card offers "Mark complete"
   *  / "Not done" on it; the server never acts on it by itself. */
  suspectedCompleteReason?: string | null
  /** Why a needs_attention/limited session is parked (server pause reason token,
   *  e.g. "all_accounts_busy", "rotation_cap", "pinned_account_limited"). */
  pausedReason?: string | null
  /** ISO instant of the earliest known usage reset for a parked session, or null. */
  pausedUntil?: string | null
  /** Server-derived: parked because no account has usage headroom (or pinned at its
   *  ceiling). Counts toward the "Rotate stalled (N)" button; relabels the pill. */
  usageStalled?: boolean
  /** The automation_id that spawned this session (e.g. 'pr-doctor'); null/absent = human-created. */
  origin?: string | null
  /** The automation's reference key (e.g. 'owner/repo#123'); null/absent when origin is absent. */
  originRef?: string | null
  /** The session whose dispatch_session call created this one (child-session spec §4.6);
   *  null/absent for a root. */
  parentSessionId?: string | null
  /** Server-derived from the automation registry: whether this session is new
   *  work (`development` — every human session, backlog and SDLC sessions) or
   *  routine housekeeping (`maintenance`) the list keeps in the Background
   *  scope until it needs a human (`session/backgroundSessions.ts`). Absent
   *  from an older server: treated as `development`, never hidden on a guess. */
  workClass?: WorkClass
  /** The spawning automation's display name (registry `name`), or the raw id
   *  for one the registry does not know; null for a human session. The browser
   *  keeps no id→name map of its own. */
  originLabel?: string | null
  /** As `originLabel`, for `assistedBy`. */
  assistedByLabel?: string | null
  /** Client-only: true while an optimistic create placeholder awaits the server. Never sent by the server. */
  pending?: boolean
  /** Position in the max-active-sessions queue (1 = next to run); null when not queued. */
  queuePosition?: number | null
  /** Why this queued session has not started (server `_queue_stall_reasons`). */
  queueStallReason?: {
    code: string
    message: string
    waitedSeconds?: number
    earliestReset?: string | null
  } | null
  /** Session kind; 'assistant' marks the singleton AI-drawer session, distinct from ordinary work sessions. */
  kind?: 'assistant' | null
}

export interface ArchivedSession {
  id: string
  name: string
  account: string
  cwd: string
  /** GitHub nameWithOwner (e.g. "cairnea/KinDash"); null for scratch/legacy rows. */
  repo: string | null
  engine: AgentEngine
  engineSessionId: string | null
  reasoningEffort?: string | null
  permissionMode: string
  createdAt: string
  archivedAt: string
  /** Per-viewer read state (D-10), same rule as `Session.unread`. */
  unread?: boolean
  /** Who archived the row: an `AUTO_ARCHIVE_PROVENANCE` actor, a person, or null/absent
   *  on servers that predate the field (FR-405). */
  archivedBy?: string | null
  /** The archiver's one-line reason, when it recorded one. */
  archiveReason?: string | null
  /** Set when a permanent delete answered 202 and the row is kept server-side: the
   *  worktree is still being removed (`pending`) or the removal is poisoned (`stuck`).
   *  Null/absent for an ordinary archived row (FR-404). */
  deleteState?: DeleteState | null
}

/** Body of a 202 from `DELETE /sessions/{id}/permanent` — see `ArchivedSession.deleteState`. */
export type DeleteState = 'pending' | 'stuck'

/** `archived_by` values that mean the system, not a person, archived the session.
 *  Mirrors `AUTO_ARCHIVE_PROVENANCE` in `server/db/models.py`. */
export const AUTO_ARCHIVE_PROVENANCE: ReadonlySet<string> = new Set(['autopilot', 'backlog-runner', 'completion'])

/** Result of a best-effort batch operation over session ids. */
export interface BatchResult {
  succeeded: string[]
  failed: { id: string; error: string }[]
}

/** A live `claude` session running outside ViberPit, discovered for adoption. */
export interface AdoptionCandidate {
  pid: number | null
  account: string | null
  cwd: string
  claudeSessionId: string
  name: string
  mapped: boolean
  tracked: boolean
  /** Machine code; the UI maps it to plain-language copy. */
  skipReason: 'unmapped' | 'tracked' | null
  /** ISO timestamp of the transcript's last activity — drives the risk signal. */
  lastActivity: string
  pidAlive: boolean
}

/** Honest result of a force-takeover adoption. */
export interface AdoptOutcome {
  session: Session
  /** false when the transcript couldn't be resumed and a fresh session was started. */
  resumed: boolean
  /** The PID that was terminated, or null if the process had already exited. */
  terminatedPid: number | null
}

export interface PullRequestInfo {
  number: number
  url: string
  state: 'open' | 'draft' | 'merged' | 'closed'
  checks: 'passing' | 'failing' | 'pending' | 'none'
  title: string
  deployed: boolean
  /** Open-stage classifier output: 'ci' | 'ready' | 'parked' | 'merged' | '' */
  stage?: string
  /** nameWithOwner of the PR's repo (populated for population/pipeline PRs). */
  repo?: string
  /** Estimated seconds until CI completes (snake_case to match backend to_dict). */
  eta_seconds?: number | null
  /** Estimated completion percent (snake_case to match backend to_dict). */
  eta_percent?: number | null
  /** True when the CI run has exceeded its expected duration. */
  eta_overdue?: boolean
  /** Lower-bound ETA seconds (optimistic confidence band). */
  eta_low_seconds?: number | null
  /** Upper-bound ETA seconds (pessimistic confidence band). */
  eta_high_seconds?: number | null
  /** Per-check drill-down groups (head commit + merge group); snake_case to match backend. */
  check_groups?: CheckGroup[]
  // The rest of `PullRequestInfo.to_dict()` (server/github/pr_status.py), declared for
  // the session PR tab (D-15). Optional: an older payload may predate any of them.
  is_draft?: boolean
  head_ref?: string
  head_sha?: string
  /** One row per check run on the head commit; `conclusion` is lowercase. */
  checks_detail?: { name: string; conclusion: string; started_at: string | null; completed_at: string | null }[]
  /** MERGEABLE | CONFLICTING | UNKNOWN. */
  mergeable?: string | null
  /** GitHub's mergeStateStatus: CLEAN | BLOCKED | BEHIND | DIRTY | UNSTABLE | DRAFT | UNKNOWN | ''. */
  merge_state_status?: string
  auto_merge_enabled?: boolean
  in_merge_queue?: boolean
  /** Label names (first 20). */
  labels?: string[]
  /** Server-computed: the PR carries `hold:human` (`PullRequestInfo.human_hold`). */
  human_hold?: boolean
}

/** One live check on a PR's head commit (`GET /api/prs/…` detail); `conclusion` lowercase, null while running. */
export interface PrDetailCheck {
  name: string | null
  status: string | null
  conclusion: string | null
  url: string | null
}

/** One comment of a review thread. `body` is the reviewer's markdown and `url` is
 *  unchecked: both are untrusted (render through the sanitized renderer, link only http(s)). */
export interface PrThreadComment {
  author: string | null
  body: string
  createdAt: string | null
  url: string | null
}

/** One review thread, in GitHub's order. `line` falls back to `originalLine`. */
export interface PrReviewThread {
  id: string
  path: string
  line: number | null
  resolved: boolean
  outdated: boolean
  comments: PrThreadComment[]
}

/**
 * `GET /api/prs/{owner}/{name}/{number}` (D-15): the cached `PullRequestInfo` with the
 * live half on top. The live `checks` LIST replaces the cached summary string, and
 * fails open to `[]` (as do `reviews` and `threads`) when the live fetch fails.
 */
export interface PrDetail extends Omit<PullRequestInfo, 'checks'> {
  checks: PrDetailCheck[]
  reviews: { author: string | null; state: string | null }[]
  threads: PrReviewThread[]
  isDraft: boolean
  autoMergeEnabled: boolean
  mergeStateStatus: string
  humanHold: boolean
  merged?: boolean
  sessionId?: string | null
}

/** `POST /api/prs/…/merge` and `…/auto-merge {enabled: false}`: gh's stderr verbatim when `ok` is false. */
export interface PrMutationResult {
  ok: boolean
  error: string
}

/** `POST /api/prs/…/auto-merge {enabled: true}` — the `ready_merge` body plus `ok` (= armed). */
export interface PrArmResult extends PrMutationResult {
  markedReady: boolean
  autoMergeArmed: boolean
  alreadyArmed: boolean
  cleanReadyToMerge: boolean
}

export interface CheckRow {
  name: string
  workflow: string | null
  status: string
  conclusion: string
  duration_seconds: number | null
  required: boolean
  overdue: boolean
  rem_low_seconds?: number | null
  rem_nominal_seconds?: number | null
  rem_high_seconds?: number | null
}

export interface CheckGroup {
  kind: 'head' | 'merge'
  checks: CheckRow[]
  total_seconds: number
  cost_usd: number | null
  eta_seconds?: number | null
}

export type NodeState = 'done' | 'active' | 'failed' | 'pending'

export interface StageNode {
  id: string
  label: string
  kind: 'ci' | 'gate' | 'queue' | 'deploy' | 'merged'
  order: number
  source: 'derived' | 'override'
}

export interface StageModel {
  repo: string
  nodes: StageNode[]
  /** Set (with empty `nodes`) when this repo's PR population has never once
   *  fetched successfully — the repo still appears with a reason instead of
   *  being silently absent from the board. */
  syncError?: string
}

export interface PipelinePr extends PullRequestInfo {
  /** The ViberPit session that authored this PR's branch, or null. */
  session: { id: string; name: string } | null
  /** Per-node placement states for this PR's position on its repo's stage track. */
  node_states?: { id: string; state: NodeState }[]
}

export interface CheckDurationStat {
  check_name: string
  event: string
  p50: number
  p90: number
  ratio: number | null
  n: number
}

export interface CheckFlakeStat {
  check_name: string
  event: string
  flake_pct: number
  flaky_commits: number
  total_commits: number
  n: number
}

export interface CheckRegressionStat {
  check_name: string
  event: string
  prior_p50: number
  recent_p50: number
  ratio: number
  since: string
}

export interface RunnerWaitStat {
  event: string
  p50: number
  p90: number
  prev_p50: number | null
  n: number
}

export interface CheckInsights {
  repo: string
  window: string
  slowest: CheckDurationStat[]
  flakiest: CheckFlakeStat[]
  regressions: CheckRegressionStat[]
  runner_wait_health: RunnerWaitStat[]
}

/**
 * One row of `GET /api/models`, for EITHER engine.
 *
 * The wire shape is a superset, not a union: `{id,label}` is what the Claude
 * catalog has always returned and what every existing caller still gets, and the
 * Codex fields below are simply ABSENT for Claude (never null-filled). One
 * endpoint and one row type is deliberate — two would put an `if (engine ===)`
 * in the picker and guarantee the two lists drift (`server/api/models.py`).
 */
export interface ModelOption {
  id: string
  label: string
  /** The catalog's own one-line description (Claude: resolved version + price). */
  description?: string
  /** Codex: this is the account's default model. */
  default?: boolean
  /** Codex: reasoning efforts this model offers. Absent/empty ⇒ no selector. */
  reasoningEfforts?: string[]
  /** Codex: the effort to preselect when this model is chosen. */
  defaultReasoningEffort?: string | null
  /** Codex: e.g. ['text','image']. */
  inputModalities?: string[]
}

export interface PendingDeploy {
  behind: boolean
  /** Sha the RUNNING edge reports on /healthz (short), falling back to the deploy
   *  checkout's HEAD when the edge is unreachable (#859). */
  liveSha: string
  targetSha: string
  /** Deploy checkout HEAD — may be ahead of liveSha after a deploy that advanced the
   *  checkout without restarting the units. Absent from pre-#859 controllers. */
  checkoutSha?: string
  commits: { sha: string; subject: string; author: string; iso: string }[]
  /** What the Deploy button can act on: "green" whenever something pending is
   *  deployable — the tip, or an older green commit when the tip is red/pending. */
  ci: string
  /** The tip's own CI verdict. Absent from pre-green-frontier controllers. */
  tipCi?: string
  /** Newest pending commit with green CI (equals targetSha when the tip is green);
   *  ""/absent when nothing pending is deployable. A partial deploy targets this. */
  deployableSha?: string
  /** How many of the pending commits a deploy of deployableSha ships. */
  deployableCount?: number
}

export interface DeployHostProgress {
  state: 'pending' | 'running' | 'done' | 'failed' | 'offline' | 'disabled' | 'unconfigured'
  step: string | null
  error: string | null
  sha: string | null
}

export interface DeployProgress {
  running: boolean
  phases: Record<string, string>
  error: string | null
  warnings: string[]
  targetSha: string
  // `failed`/`gaveUp` are the daemon's LIVE unresolved set (reconciled edge-side),
  // not the controller's frozen deploy-time list — so the banner clears as autopilot
  // recovers sessions. `gaveUp` = capped-out recovery, kept visible for a human.
  // `replayed` = mid-turn sessions whose interrupted prompt was re-issued after
  // the restart (issue #864) — a subset of `restored`.
  restore?: { restored?: string[]; failed: string[]; gaveUp?: string[]; replayed?: string[] }
  // Per-fleet-runner progress during the `runners` phase, keyed by host name.
  // Absent/empty when the deploy was a no-op (already up to date).
  hosts?: Record<string, DeployHostProgress>
}

export interface DeployStatusResponse {
  pending: PendingDeploy
  deploy: DeployProgress
}

/** Issue #434: daemon lifecycle health for the dashboard indicator. Mirrors the
 *  DaemonHealthMonitor snapshot from GET /api/daemon/health. `available` is false in
 *  in-process (dev) mode, which has no separate daemon to watch. */
export interface DaemonHealth {
  available: boolean
  /** Current daemon process epoch (`<start_ms_hex>-<pid>-<uuid8>`); null when unavailable. */
  epoch: string | null
  /** ISO time the current daemon generation started; null when unknown. */
  startedAt: string | null
  /** Seconds the current daemon generation has been up; null when unknown. */
  uptimeSec: number | null
  /** Restarts observed by the edge in the last 24h (0 = healthy/steady). */
  restartCount24h: number
  /** ISO time of the most recent observed restart (or the watchdog file), null if none. */
  lastRestartAt: string | null
  /** Seconds since the last successful /info probe; null if never probed. Issue #766:
   *  a non-null value > stale_after_s means the daemon is unreachable (available=false). */
  lastSeenAgoSec: number | null
}

export interface ApiError {
  status: number
  error: { code: string; message: string }
}

export interface AllLimitedError extends ApiError {
  earliestReset: string | null
}

/**
 * A device-code login, for EVERY provider that uses one.
 *
 * Was `CopilotAddState`. GitHub Copilot and OpenAI/ChatGPT run the identical
 * state machine and the backend spells them identically on purpose
 * (`server/codex/auth_types.py:LoginSnapshot.to_wire` vs the Copilot add
 * routes), so a second provider-named copy of this interface would be the
 * parallel-implementation shape this repo bans — and would invite a second
 * device-code panel to drift from the first.
 *
 * `userCode` / `verificationUri` are the ONLY login details allowed out of the
 * authority: single-use, short-lived and useless without the operator's own
 * session. They must never be persisted, cached to storage, or put in an error
 * or analytics payload.
 */
export interface DeviceCodeState {
  state: 'pending' | 'awaiting_authorization' | 'authorized' | 'failed'
  userCode: string | null
  verificationUri: string | null
  /** Why a `failed` login failed, already scrubbed server-side. */
  error?: string | null
  /** Bumps per login attempt; lets a late poll be recognised as stale. */
  generation?: number | null
}

export interface McpAuthState {
  state: 'idle' | 'starting' | 'awaiting_redirect' | 'exchanging' | 'success' | 'error' | 'cancelled'
  server?: string | null
  message?: string | null
  authUrl?: string | null
  startedAt?: number | null
}

// --- Library (plugins / skills / commands / MCP) ---

export interface LibraryComponentCounts {
  commands: number
  skills: number
  agents: number
  mcpServers: number
  hooks: number
}

export interface LibraryPlugin {
  id: string
  name: string
  marketplace: string
  enabled: boolean
  version?: string | null
  installPath?: string | null
  installedAt?: string | null
  lastUpdated?: string | null
  description?: string | null
  category?: string | null
  components: LibraryComponentCounts
  tokenCost?: { alwaysOn: number; onInvoke: number } | null
  /** D3: the CLI updates this plugin's marketplace on startup. */
  autoUpdate?: boolean
  /** The marketplace's `source` object from `known_marketplaces.json` (untrusted), or null. */
  source?: unknown
}

export interface LibraryPluginDetail extends LibraryPlugin {
  commands: { path: string; description?: string | null }[]
  skills: { name: string; description?: string | null }[]
  agents: string[]
  mcpServers: { name: string; transport: string }[]
  hasHooks: boolean
}

/** D-16c: `confirmed` = installable at `confirmedSource`; anything else must be (re-)confirmed. */
export type MarketplaceCuration = 'confirmed' | 'unconfirmed' | 'source_changed'

export interface LibraryMarketplace {
  name: string
  /** The raw `source` object from `known_marketplaces.json` (untrusted). */
  source?: unknown
  lastUpdated?: string | null
  autoUpdate?: boolean
  /** What a Confirm must echo back; null = cannot be confirmed (local, http, pinned, unknown). */
  normalizedSource?: string | null
  confirmedSource?: string | null
  curation?: MarketplaceCuration
}

export interface LibraryPluginsResponse {
  plugins: LibraryPlugin[]
  marketplaces: LibraryMarketplace[]
  /** The `VIBERPIT_PLUGIN_INSTALL_ENABLED` kill switch: false hides install, update, add and confirm. */
  installEnabled?: boolean
}

/** One host's answer to a fanned-out plugin operation (D2). `noop` = already in the goal state. */
export interface PluginHostOutcome {
  host: string
  outcome: 'ok' | 'noop' | 'failed'
  failureCode?: string
  message?: string
  version?: string
  marketplace?: string
  reason?: string
}

/** Every plugin/marketplace mutation answers this, 200 even on a partial failure. */
export interface PluginOpResult {
  op: string
  ok: boolean
  hosts: PluginHostOutcome[]
}

/** One session's (or, with no `sessionId`, one failed host's) answer to a live plugin reload. */
export interface PluginSessionOutcome {
  host: string
  sessionId?: string
  name?: string
  outcome: 'applied' | 'held' | 'busy' | 'skipped' | 'failed'
  failureCode?: string
  message?: string
  plugins?: string[]
  cacheImpact?: Record<string, unknown>
}

/** `POST /library/plugins/reload`: 200 even when some session or host failed. */
export interface PluginReloadResult {
  op: 'reload_plugins'
  ok: boolean
  sessions: PluginSessionOutcome[]
}

export interface PluginComponentsSummary {
  hooks: number
  mcpServers: number
  lspServers?: number
  agents: number
  skills: number
}

export interface PluginBrowseEntry {
  pluginId: string
  name: string
  description: string | null
  marketplace: string
  version: string | null
  /** True only for reviewed Anthropic Directory listings (the server never sends unreviewed ones). */
  reviewed: boolean
  /** null = unknown: the consent card says so. */
  components: PluginComponentsSummary | null
  installed: boolean
  /** What a Directory listing installs from (its reviewed repository, `@ <commit>` when
   *  pinned); null for a marketplace entry, whose marketplace's own source is shown. */
  source?: string | null
}

export interface PluginBrowseResponse {
  plugins: PluginBrowseEntry[]
  total: number
  offset: number
  limit: number
  installEnabled: boolean
}

export interface PluginBrowseQuery {
  q: string
  marketplace: string
  offset: number
  limit: number
}

export interface LibrarySkill {
  name: string
  description?: string | null
  source: string          // 'user' | plugin id
  readonly: boolean
  parseError?: boolean
}

export interface LibraryCommand {
  path: string
  name: string
  description?: string | null
  source: string
  readonly: boolean
  parseError?: boolean
}

export interface McpServerConfig {
  type?: string
  command?: string
  args?: string[]
  env?: Record<string, string>
  url?: string
  httpUrl?: string
  headers?: Record<string, string>
  [key: string]: unknown
}

/** One MCP server's live state inside a session (SDK get_mcp_status). */
export interface McpServerState {
  name: string
  status: string
  error: string | null
  toolCount: number | null
  scope: string | null
  /** 'oauth' when the server signs in through MCP OAuth (Reauth is offered); null/absent otherwise. */
  auth?: 'oauth' | null
  /** The server's tools with their effective state (D-16b). Served by `GET /sessions/{id}/mcp` and
   *  the toggle replies only — the live `mcpStatus` event omits it (absent). `null` is the
   *  "unavailable" signal (Codex, a kill switch, a `toolCount`-only status): no switches. */
  tools?: McpTool[] | null
  /** False when the CLI could not apply the tool settings (every tool is on). Absent on `mcpStatus`. */
  toolsEnforced?: boolean
}

/** One MCP tool as the server serves it (D-16b; `server/mcp_scope/resolve.py:tools_wire`). */
export interface McpTool {
  name: string
  /** At most 300 chars; null when the server gave none. */
  description: string | null
  annotations: { readOnly: boolean | null; destructive: boolean | null; openWorld: boolean | null }
  enabled: boolean
  /** `session` when this session overrides the tool; `default` otherwise (always, in Settings). */
  source: 'default' | 'session'
}

/** One observed (account, host, server) status row — from a live session or a probe. */
export interface McpStatusRow {
  account: string
  host: string
  server: string
  status: string
  error: string | null
  toolCount: number | null
  scope: string | null
  source: 'session' | 'probe'
  sessionId: string | null
  observedAt: string
  /** False when the server ignores this row (stale, or a probe of a non-enabled account). */
  counted: boolean
}

/** Standing of the shared OAuth grant: never signed in, dead, expired, expiring soon, live, or n/a. */
export type McpGrant = 'never' | 'dead' | 'expired' | 'expiring' | 'live' | 'none'

/** The server's one truthful status — what the card shows, instead of folding rows client-side. */
export interface McpOverall {
  status: string | null
  error: string | null
  grant: McpGrant
}

export interface LibraryMcpServer {
  name: string
  source: string
  /** Plugin manifest name (plugin entries only); server scope keys derive from this, never from `source`. */
  pluginName?: string
  readonly: boolean
  transport: 'stdio' | 'http' | 'sse'
  config: McpServerConfig
  overall: McpOverall
  status: McpStatusRow[]
}

export type ParityCellState =
  | 'present' | 'missing' | 'not_eligible' | 'needs_relogin' | 'unknown' | 'private_copy'

export interface ParityRow {
  kind: 'connector' | 'skill' | 'agent'
  /** `dir:<uuid>` or `url:<https url>` for connectors. */
  key: string
  label: string
  identity: 'shared' | 'per_account' | 'lifted_pending'
  cells: Record<string, ParityCellState>
  /** Only for `lifted_pending`: the shared server still awaiting sign-in. */
  server_name?: string | null
}

export interface ParityMatrix {
  accounts: string[]
  rows: ParityRow[]
}

export interface LiftConnectorResult {
  server_name: string
  created: boolean
}

export interface McpScope {
  servers: Record<string, {
    defaultEnabled: boolean
    /** The last-seen tool list with each tool's Settings default (D-16b); null until a Test or a
     *  live session has seen one. */
    tools?: McpTool[] | null
    /** When that list was seen (ISO); drives "Seen <relative time>". */
    toolsSeenAt?: string | null
  }>
  rules: { repo: string; server: string; enabled: boolean }[]
}

export interface LibraryContent {
  name?: string
  path?: string
  content: string
  readonly: boolean
}

/** One loaded memory file of a session, read through `GET /sessions/{id}/memory-file?path=` (D-13).
 *  `path` is one of the session's `memoryFiles`; any refusal is a 404 `MEMORY_FILE_UNKNOWN`. */
export interface MemoryFileContent {
  path: string
  /** The CLI's type (`User`, `Project`, `Local`, `Managed`, `AutoMem`, …). */
  type: string
  text: string
  /** `text` is the first 256 kB of a larger file. */
  truncated: boolean
  /** True only for the shared user file, which Settings › Memory edits. */
  editable: boolean
}

/** The shared user memory file (`~/.claude/CLAUDE.md`), `GET /settings/memory` (D-13).
 *  `etag` is sha256 of the content, `""` while the file does not exist. */
export interface UserMemory {
  text: string
  etag: string
  exists: boolean
}

/** One style `GET /settings/output-styles` offers as the Settings default (D-16a): the
 *  five built-ins first, then the shared `~/.claude/output-styles/*.md` files. Plugin
 *  styles are never listed here — a session can still pick one from its own list. */
export interface OutputStyleInfo {
  name: string
  source: 'builtin' | 'user'
  description: string | null
  /** A user style's file name (e.g. `terse.md`), for the read-only viewer. */
  path?: string
}

/** A user style's file, `GET /settings/output-styles/{path}` (read-only, D-16a). */
export interface OutputStyleFile {
  name: string
  path: string
  content: string
}

/** `PUT /settings/memory`: the new etag, and a note on how long other hosts take to see it. */
export interface UserMemorySaved {
  etag: string
  propagation?: string | null
}

// Per-account spawn defaults (#599)
export interface AccountDefaults {
  defaultModel: string | null
  defaultPermissionMode: string | null
  envOverrides: Record<string, string> | null
  /** Action to take when a model requires approval: 'approve' | 'deny' | null (ask). */
  modelApprovalAction: string | null
}

// Session Preset (#597)
export interface SessionPreset {
  id: string
  name: string
  repo: string | null
  account: string | null
  model: string | null
  permissionMode: string | null
  initialPrompt: string | null
  branchStrategy: string | null
  permissionProfileId: string | null
  createdAt: string | null
  updatedAt: string | null
}

// Prompt Template (#598)
export interface TemplateVariable {
  name: string
  description?: string
  default?: string
}

export interface PromptTemplate {
  id: string
  name: string
  content: string
  variables: TemplateVariable[]
  tags: string[]
  createdAt: string | null
  updatedAt: string | null
}

// Dispatch assess (#dispatch-auto-select)
export interface AssessResponse {
  model: string | null
  refined_prompt: string | null
}

// Dispatch wrong-repository check — `POST /api/dispatch/repo-check`.
// `suggested_repo` is non-null only when the server is confident the prompt
// belongs to a different repo than the one it was asked about.
export interface RepoCheckResponse {
  suggested_repo: string | null
  reason: string | null
}

// Permission Profile (#600)
export interface PermissionProfile {
  id: string
  name: string
  description: string | null
  mode: string | null
  patterns: string[]
  createdAt: string | null
  updatedAt: string | null
}

// ── Standing always-allow rules (server/api/permission_rules.py) ─────────────
export type RuleScope = 'session' | 'repo' | 'global'

export interface RulePreview {
  valid: boolean
  level: 'ok' | 'warn' | 'refuse'
  reasons: string[]
  description: string | null
  needsConfirmation: boolean
  /** null when the permId is not (or no longer) pending. */
  coversRequest: boolean | null
  alsoPending: number
}

export interface RuleWire {
  id: string
  profileId: string
  pattern: string
  description: string
  scope: RuleScope
  scopeKey: string | null
  position: number
  createdBy: string
  createdVia: string
  createdAt: string | null
  hitCount: number
  lastHitAt: string | null
}

export interface GrantResult {
  rule: RuleWire
  resolvedPermIds: string[]
}

// ── Move to host (D-17) ───────────────────────────────────────────────────────
// `GET /api/sessions/{id}/move/preflight` and `POST /api/sessions/{id}/move`
// (`server/api/sessions.py`; codes in `server/sessions/session_move.py`).

/** One verdict: `reason` is a `MOVE_*` code (null when ok); `message` is the server's
 *  own sentence. Extras ride along (`movingTo`, `children`, `dirtyPaths` …). */
export interface MoveVerdict {
  ok: boolean
  reason: string | null
  message: string
  [extra: string]: unknown
}

/** A background task that stops on the source and is re-armed on the target. */
export interface MoveBackgroundTask {
  kind: string
  name: string
  description?: string
  replayable?: boolean
}

/** `GET /sessions/{id}/worktree/preflight` (D-19): what Discard and Repair would do.
 *  `dirty` is a file count, `unpushed` a commit count against `origin`; null = git
 *  could not say. `sessionBranch`: Discard deletes `branch` (a session branch) —
 *  false keeps it. `restoreHint` is the restore command with a placeholder ref, set
 *  when there is anything the discard will save. */
export interface WorktreePreflight {
  sessionId: string
  path: string | null
  managed: boolean
  present: boolean
  state: 'present' | 'missing' | 'empty' | 'not_a_worktree' | 'none'
  branch: string | null
  sessionBranch: boolean
  /** D-22 (read-only): does ViberPit's ownership record vouch for `branch`? `unknown` =
   *  it could not be read. Absent from an older daemon. */
  branchOwnership?: 'owned' | 'unowned' | 'unknown' | null
  /** `branch` has a built-in or the configured session-branch prefix, i.e. it LOOKS
   *  like a ViberPit branch — the only case a "kept on cleanup" note is worth showing. */
  branchPrefixed?: boolean
  dirty: number | null
  unpushed: number | null
  recoveryRefs: string[]
  restoreHint: string | null
  busy: boolean
  canDiscard: boolean
  canRepair: boolean
}

/** A session's sandbox (D-23), from the session payload. `reason` is set only when
 *  `state === 'failed'`. `pending`: asked for, not verified yet (e.g. detached). */
export interface SessionSandbox {
  enabled: boolean
  state: 'off' | 'pending' | 'active' | 'failed'
  reason: string | null
}


/** One host preflight check. `name`: bwrap, bwrap_version, socat, bwrap_probe, seccomp_helper, proxy_socket_dir, gh, cli_version. */
export interface SandboxCheck {
  name: string
  ok: boolean
  detail: string | null
}

/** `GET /sessions/{id}/sandbox` (D-23): the Environment card's facts, read on the owning
 *  daemon. `capability` false hides the toggle. `unavailableReason` is the first failed
 *  preflight check's detail. `canToggle`: capable, not busy, not ended, and either on
 *  already (off is always allowed) or `available`. */
export interface SandboxFacts {
  sessionId: string
  host?: string | null
  capability: boolean
  enabled: boolean
  state: SessionSandbox['state']
  reason: string | null
  held: boolean
  busy: boolean
  available: boolean
  unavailableReason: string | null
  preflight: { ok: boolean; reason: string | null; checks: SandboxCheck[]; cliVersion: string | null } | null
  canToggle: boolean
  allowedDomains: string[]
}

/** `POST /sessions/{id}/remote-control {enabled}`: applied live, no respawn. `url` is the
 *  Claude-app link while on (null when off, or when the bridge did not answer one). */
export interface RemoteControlResult {
  enabled: boolean
  url: string | null
}

/** `POST /sessions/{id}/sandbox`: both directions respawn. A respawn whose sandbox failed
 *  still answers 200, with `state: 'failed'`, `held: true` and `respawned: false`. */
export interface SandboxToggleResult {
  sessionId: string
  enabled: boolean
  state: SessionSandbox['state']
  reason: string | null
  held: boolean
  respawned: boolean
}

/** `POST /sessions/{id}/worktree/discard` — the session is archived. `recoveryRefs`
 *  is every ref kept for it (this discard's first); `restoreCommand` restores the first. */
export interface WorktreeDiscardResult {
  discarded: true
  recoveryRefs: string[]
  restoreCommand: string | null
  path: string | null
  branch: string | null
  branchDeleted: boolean
}

/** One recovery ref kept for a session (D-21), decoded from its name. `restoreCommand`
 *  (shell-quoted) restores this ref. */
export interface RecoveryRef {
  ref: string
  reason: string
  sha: string
  createdAt: string
  restoreCommand: string
}

/** `GET /sessions/{id}/recovery-refs` (D-21) — live or archived, newest first; empty
 *  `refs` when there is nothing (or no clone). */
export interface SessionRecoveryRefs {
  refs: RecoveryRef[]
}

/** One entry of a session's lifecycle timeline (server/sessions/provenance.py, #947).
 *  `detail`'s shape is per kind: `spawn_failed` → `SpawnFailure`; `auto_archived` →
 *  `{by, reason}`; `hold_lost` → `LostHold`; `rotated_account` → `{from, reason, attempt}`;
 *  `delete_retry` → `{strike, error, stuck}`; `interrupted` → `{kind: 'host_lost', fromStatus,
 *  host}`; `moved_host` → `{from, to, reason, resume: 'transcript' | 'fresh' | 'queued' |
 *  'deferred' | 'failed' | 'handed_back'}` (spec 002 FR-203/204, #949). Unknown kinds are rendered by name,
 *  never dropped. */
export interface SessionTimelineEvent {
  id: string
  kind: string
  ts: string | null
  detail: Record<string, unknown>
}

/** `GET /sessions/{id}/events` — newest first; empty when there is nothing. */
export interface SessionEvents {
  events: SessionTimelineEvent[]
}

/** One file of a `SendUserFile` call (#3487): `url` (`/api/attachments/{id}`) when the
 *  owning daemon ingested it as an image, else null with a short `reason`
 *  (`not_found`, `not_image`, `too_large`, …). `path` is as the call wrote it. */
export interface IngestedSentFile {
  path: string
  url: string | null
  mediaType: string | null
  reason: string | null
}

/** `POST /sessions/{id}/sent-files/{toolUseId}`. */
export interface SentFilesIngest {
  files: IngestedSentFile[]
}

/** `POST /sessions/{id}/worktree/repair`. */
export interface WorktreeRepairResult {
  repaired: true
  path: string | null
  branch: string | null
  recoveryRefs: string[]
}

export interface MovePreflight {
  sessionId: string
  source: string
  /** One entry per fleet host other than the source. */
  hosts: ({ name: string } & MoveVerdict)[]
  /** Null when the source daemon did not answer. `paths` is capped (50). */
  dirty: { count: number; paths: string[] } | null
  /** Asked only when dirty; null = unknown, which is treated as public. */
  repoPrivate: boolean | null
  backgroundTasks: MoveBackgroundTask[]
  factsError: string | null
  target?: string
  verdict: MoveVerdict
}

/** `POST …/move` success (200). A failure is a `{detail: {code, message, outcome?}}`. */
export interface MoveResult {
  sessionId: string
  from: string
  to: string
  outcome: 'moved'
  finalized: boolean
  recoveryRef: string | null
  session: Session | null
}

/** How THIS viewer opens a detected dev server (D-18), chosen by the server per
 *  request from the viewer's tailnet node. Every `url` is built server-side from
 *  detected data; the UI opens it as given and never builds or edits one. */
export type DevServerOpen =
  | { kind: 'local-link'; url: string }
  | { kind: 'tailnet-link'; url: string; note?: string }
  /** No link reaches this viewer. */
  | { kind: 'none'; reason: string }

/** One dev server the session started. `label` and `title` are untrusted text
 *  (a command line, a page's `<title>`): render them as text only. */
export interface DevServer {
  port: number
  address: string
  /** `address`: bound to one non-loopback address (the tailnet IP, a LAN IP). */
  bind: 'loopback' | 'all' | 'address'
  pid: number
  label: string
  title?: string
  note?: string
  open: DevServerOpen
}

/** `GET /api/sessions/{id}/dev-servers`. `enabled: false` means detection is
 *  switched off (`VIBERPIT_DEV_SERVER_DETECT_ENABLED`); absent means on. */
export interface DevServers {
  host: string
  servers: DevServer[]
  enabled?: boolean
}

/** `POST /api/sessions/{id}/dev-servers/{port}/open` success. */
export interface DevServerOpened {
  ok: true
  port: number
  url: string
}
