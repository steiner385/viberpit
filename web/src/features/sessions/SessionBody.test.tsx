import { render, screen, fireEvent, within } from '@testing-library/react'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { MemoryRouter } from 'react-router-dom'
import { SessionBody } from './SessionBody'
import type { SessionRuntime } from '@/session/useSessionRuntime'
import type { Block } from '@/session/reducer'
import { transcriptReducer, initialTranscript } from '@/session/reducer'
import type { SessionEvent } from '@/session/events'
import * as hooks from '@/api/hooks'
import { queryResult } from '@/test/reactQuery'
import type { AgentCapabilities, EngineOffer, Session } from '@/api/types'
import { session as makeSession } from '@/test/factories'
import { setElementWidth, resetElementWidth } from '@/test/elementWidth'
import { EMPTY_BACKGROUND_WORK_VIEW } from '@/session/selectors'

// SessionBody now calls useModels/useAccounts/useSessions (account+model switchers).
// Stub them so this layout test needs no QueryClientProvider or network.
// `vi.hoisted` because the mock factory below is hoisted above ordinary consts.
const { useEngineOffers } = vi.hoisted(() => ({
  useEngineOffers: vi.fn((): { engine: string; capabilities?: unknown }[] => []),
}))

// Dev-server presence (D-18) lists the Browser tab; none here.
vi.mock('@/api/devServers', () => ({ useSessionDevServers: () => ({ servers: null, refetch: () => {} }) }))

vi.mock('@/api/hooks', () => ({
  // Rail cards (SessionBody → SessionRail): MCP list, rules, account pin, sub-agents.
  useSessionMcp: vi.fn(() => ({ data: undefined })),
  usePermissionRules: vi.fn(() => ({ data: [] })),
  useMemoryFile: vi.fn(() => ({ data: undefined })),
  useRevokePermissionRule: vi.fn(() => ({ mutateAsync: vi.fn(), isPending: false })),
  useReconnectSessionMcp: vi.fn(() => ({ mutate: vi.fn(), isPending: false, isError: false, error: null })),
  useModels: vi.fn(() => ({ data: [] })),
  useAccounts: vi.fn(() => ({ data: [] })),
  useSessions: vi.fn(() => ({ data: [] })),
  // Engine capabilities. `useEngineCapabilities` DELEGATES to the mocked
  // `useEngineOffers` rather than being a second stub, so a test that seeds
  // offers still drives the gate it is asserting on.
  useEngineOffers,
  useEngineCapabilities: (engine?: string) =>
    useEngineOffers().find(
      (o: { engine: string }) => o.engine === (engine ?? 'claude_code'),
    )?.capabilities,
  useSessionsViewing: vi.fn(),
  useModelApproval: vi.fn(() => ({ mutate: vi.fn() })),
  // "Mark complete" / "Not done" on a handed-back session's summary card.
  useResolveSuspectedComplete: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  // Auto-viewed (D-10): opening the session posts `viewed`.
  useMarkSessionViewed: vi.fn(() => ({ mutate: vi.fn() })),
  // The worktree diff summary (SessionBody's Changes tab, SessionHeader's +N −M chip).
  useSessionDiff: vi.fn(() => ({ data: undefined })),
  useForkSession: vi.fn(() => ({ fork: vi.fn(), isPending: false })),
  useRewindSession: vi.fn(() => ({ preview: vi.fn(), rewind: vi.fn() })),
  useUndoRewind: vi.fn(() => ({ undo: vi.fn(), isPending: false })),
  useSetAccountPin: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  useSetPrAutofix: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  useAddCopilotAccount: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  useCopilotAddStatus: vi.fn(() => ({ data: undefined, isLoading: false })),
  useCancelCopilotAdd: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  useAssessDispatch: vi.fn(() => ({ assess: vi.fn() })),
}))

// Regression: the desktop master-detail shell renders SessionBody but previously
// did NOT render PendingQuestionPanel, so a live AskUserQuestion (filtered out of
// the inline transcript by Turn) appeared nowhere on desktop and was unanswerable.
// PendingQuestionPanel now lives inside SessionBody, so both layouts surface it.

const question = (id: string, live: boolean): Block => ({
  kind: 'question', id, questionId: id, header: id, question: `${id}?`,
  options: [{ label: 'Yes' }], multiSelect: false, live,
})

function makeRuntime(blocks: Block[]): SessionRuntime {
  return {
    sessionId: 's1',
    state: {
      turns: [{ id: 't1', role: 'assistant', blocks }],
      openBlockId: null,
      status: { state: 'idle', count: 0 },
      title: null, model: null, usage: null,
      replaying: false, error: null, queued: [], rotations: [], latestSuggestions: [],
    },
    suggestions: [],
    mode: 'interactive',
    toolDetailMode: 'auto',
    thinkingCollapsed: true,
    connectionState: 'connected',
    title: 'Test', account: 'acct', quota: null, contextPct: null, subAgents: [], backgroundWork: EMPTY_BACKGROUND_WORK_VIEW,
    hasOpenAction: false,
    armedQuestionId: null, chatArmed: false,
    onDecision: vi.fn(), onAnswer: vi.fn(), onChat: vi.fn(), onPrompt: vi.fn(),
    onInterrupt: vi.fn(), onSetMode: vi.fn(), onCancelQueued: vi.fn(),
  } as unknown as SessionRuntime
}

/** `SessionBody` reads `?view=` via `useSearchParamState`, which needs a router. */
function renderBody(ui: React.ReactElement) {
  return render(<MemoryRouter initialEntries={['/sessions/s1']}>{ui}</MemoryRouter>)
}

function makeEmptyRuntime(): SessionRuntime {
  return {
    sessionId: 's1',
    state: {
      turns: [],
      openBlockId: null,
      status: { state: 'idle', count: 0 },
      title: null, model: null, usage: null,
      replaying: false, error: null, queued: [], rotations: [], latestSuggestions: [],
    },
    suggestions: [],
    mode: 'interactive',
    toolDetailMode: 'auto',
    thinkingCollapsed: true,
    connectionState: 'connected',
    title: 'Test', account: 'acct', quota: null, contextPct: null, subAgents: [], backgroundWork: EMPTY_BACKGROUND_WORK_VIEW,
    hasOpenAction: false,
    armedQuestionId: null, chatArmed: false,
    onDecision: vi.fn(), onAnswer: vi.fn(), onChat: vi.fn(), onPrompt: vi.fn(),
    onInterrupt: vi.fn(), onSetMode: vi.fn(), onCancelQueued: vi.fn(),
  } as unknown as SessionRuntime
}

describe('SessionBody', () => {
  beforeEach(() => {
    // WorkingIndicator (rendered for busy states) reads prefers-reduced-motion.
    Object.defineProperty(window, 'matchMedia', {
      writable: true,
      value: vi.fn().mockImplementation((query: string) => ({
        matches: false, media: query, addEventListener: vi.fn(), removeEventListener: vi.fn(),
      })),
    })
    vi.mocked(hooks.useModels).mockReturnValue(queryResult([]))
    vi.mocked(hooks.useAccounts).mockReturnValue(queryResult([]))
    vi.mocked(hooks.useSessions).mockReturnValue(queryResult([]))
    vi.mocked(hooks.useEngineOffers).mockReturnValue([])
    vi.mocked(hooks.useSessionDiff).mockReturnValue(
      { data: undefined } as unknown as ReturnType<typeof hooks.useSessionDiff>,
    )
  })

  it('marks the open session viewed once it renders (D-10 auto-viewed)', () => {
    const mutate = vi.fn()
    vi.mocked(hooks.useMarkSessionViewed).mockReturnValue(
      { mutate } as unknown as ReturnType<typeof hooks.useMarkSessionViewed>,
    )
    vi.mocked(hooks.useSessions).mockReturnValue(queryResult([
      makeSession({ id: 's1', updatedAt: '2026-11-03T10:00:00Z', unread: true }),
    ]))
    renderBody(<SessionBody rt={makeRuntime([])} />)
    expect(mutate).toHaveBeenCalledTimes(1)
    expect(mutate).toHaveBeenCalledWith('s1')
  })

  it('marks the recovery request as suggested rather than user-authored', () => {
    vi.mocked(hooks.useSessions).mockReturnValue(queryResult([
      makeSession({ id: 's1', interruptedFromStatus: 'waiting_input' }),
    ]))
    const rt = makeRuntime([])
    renderBody(<SessionBody rt={rt} />)
    fireEvent.click(screen.getByRole('button', { name: 'Ask again' }))
    expect(rt.onPrompt).toHaveBeenCalledWith(expect.stringContaining('Please re-request'), [], undefined, 'suggested')
  })

  it('shows the lost hold content instead of the bare notice when the record carries it (FR-406)', async () => {
    vi.mocked(hooks.useSessions).mockReturnValue(queryResult([
      makeSession({
        id: 's1', interruptedFromStatus: 'waiting_input',
        lostHold: {
          kind: 'permission', holdId: 'h1', createdAt: '2026-11-26T10:00:00Z',
          content: { tool: 'Bash', input: { command: 'git push --force-with-lease' }, turnId: 't1', permId: 'p1' },
        },
      }),
    ]))
    const rt = makeRuntime([])
    renderBody(<SessionBody rt={rt} />)
    // The banner is lazy (off the initial chunk); the notice must never show meanwhile.
    expect(screen.queryByTestId('interrupted-ask-notice')).toBeNull()
    expect(await screen.findByTestId('lost-hold-banner')).toHaveTextContent('Bash: git push --force-with-lease')
    expect(screen.queryByTestId('interrupted-ask-notice')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Ask again' }))
    expect(rt.onPrompt).toHaveBeenCalledTimes(1)
    const [text, attachments, replyTo, origin] = vi.mocked(rt.onPrompt).mock.calls[0]
    expect(attachments).toEqual([])
    expect(replyTo).toBeUndefined()
    expect(origin).toBe('suggested')
    expect(text).toContain('Bash: git push --force-with-lease')
    expect(text).toContain('nothing was approved or answered')
    // FR-306: the recovery prompt never decides the hold for the user.
    expect(text.toLowerCase()).not.toMatch(/\b(approve|allow|deny|yes|go ahead|proceed)\b/)
  })

  it('renders the pinned answer panel for a LIVE open question (desktop + mobile)', () => {
    renderBody(<SessionBody rt={makeRuntime([question('a', true)])} />)
    expect(screen.getByTestId('pending-question-panel')).toBeInTheDocument()
  })

  it('does not render the panel when the only question is historical (replayed)', () => {
    renderBody(<SessionBody rt={makeRuntime([question('a', false)])} />)
    expect(screen.queryByTestId('pending-question-panel')).toBeNull()
  })

  it('renders "Queued — position 3" placeholder for a queued session with queuePosition 3', () => {
    vi.mocked(hooks.useSessions).mockReturnValue({
      data: [{ id: 's1', status: 'queued', queuePosition: 3 }],
    } as ReturnType<typeof hooks.useSessions>)
    renderBody(<SessionBody rt={makeEmptyRuntime()} />)
    expect(screen.getByText(/Queued — position 3/i)).toBeInTheDocument()
  })

  // D-11: the post-turn summary card is the transcript's tail row; it replaced the
  // pinned Your-turn panel (and its "Likely complete" branch).
  it('ends a finished turn with the summary card and its one-tap suggestion replies', () => {
    // `rt.suggestions` is the runtime's one derivation (live event, else the record
    // cache — see useSessionRuntime.test "suggestions"); the card reads only that.
    const rt = makeRuntime([])
    rt.state.status = { state: 'done', count: 0 }
    rt.suggestions = ['Run the tests']
    renderBody(<SessionBody rt={rt} />)
    const card = screen.getByRole('region', { name: 'Turn summary' })
    expect(within(screen.getByTestId('transcript-scroll')).getByRole('region', { name: 'Turn summary' })).toBe(card)
    expect(card).toHaveTextContent('Your turn')
    fireEvent.click(within(card).getByRole('button', { name: 'Run the tests' }))
    expect(rt.onPrompt).toHaveBeenCalledWith('Run the tests', [], undefined, 'suggested')
  })

  it('leads a handed-back card with the reason, and Mark complete / Not done answer the hint', () => {
    // The critique's P0: a handed-back session (the only needs-you state with no
    // card to answer) opened onto raw transcript with the ask at the bottom. The
    // record carries the session's own sentence and the server's "likely
    // complete" hint; the runtime carries the suggestions.
    const mutate = vi.fn()
    vi.mocked(hooks.useResolveSuspectedComplete).mockReturnValue(
      { mutate, isPending: false } as unknown as ReturnType<typeof hooks.useResolveSuspectedComplete>,
    )
    vi.mocked(hooks.useSessions).mockReturnValue(queryResult([makeSession({
      id: 's1', status: 'handed_back',
      handBackReason: 'Say go and I will start document',
      suspectedCompleteReason: 'PR #2522 merged',
    })]))
    const rt = makeRuntime([])
    rt.state.status = { state: 'handed_back', count: 0 }
    rt.suggestions = ['Go', 'Skip document for now']
    renderBody(<SessionBody rt={rt} />)
    const card = screen.getByRole('region', { name: 'Turn summary' })
    expect(card).toHaveTextContent('Handed back')
    expect(card).toHaveTextContent('Say go and I will start document')
    expect(card).toHaveTextContent('Likely complete')
    fireEvent.click(screen.getByRole('button', { name: 'Skip document for now' }))
    expect(rt.onPrompt).toHaveBeenCalledWith('Skip document for now', [], undefined, 'suggested')
    fireEvent.click(screen.getByRole('button', { name: /mark complete/i }))
    expect(mutate).toHaveBeenCalledWith({ id: 's1', decision: 'confirm' })
    fireEvent.click(screen.getByRole('button', { name: /not done/i }))
    expect(mutate).toHaveBeenCalledWith({ id: 's1', decision: 'reject' })
  })

  it('shows no summary card while a turn is running', () => {
    const rt = makeRuntime([])
    rt.state.status = { state: 'in_progress', count: 1 }
    renderBody(<SessionBody rt={rt} />)
    expect(screen.queryByRole('region', { name: 'Turn summary' })).toBeNull()
  })

  it('notes a mid-turn hand-back ("Asked you") while the turn is still running', () => {
    vi.mocked(hooks.useSessions).mockReturnValue(queryResult([makeSession({
      id: 's1', status: 'in_progress', handBackReason: 'Which database should I use?',
    })]))
    const rt = makeRuntime([])
    rt.state.status = { state: 'in_progress', count: 1 }
    renderBody(<SessionBody rt={rt} />)
    const card = screen.getByRole('region', { name: 'Turn summary' })
    expect(card).toHaveTextContent('Asked you')
    expect(card).toHaveTextContent('Which database should I use?')
  })

  it('lists the turn\'s files, and Open Changes switches to the Changes view', () => {
    vi.mocked(hooks.useSessionDiff).mockReturnValue({
      data: { files: [{ path: 'src/a.ts', additions: 1, deletions: 1 }] },
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof hooks.useSessionDiff>)
    const rt = makeRuntime([{
      kind: 'tool', id: 'b1', toolId: 'x1', name: 'Edit', toolKind: 'edit',
      input: { file_path: '/repo/src/a.ts', old_string: 'a', new_string: 'b' }, result: { ok: true, payload: {} },
    }])
    rt.state.status = { state: 'done', count: 0 }
    renderBody(<SessionBody rt={rt} />)
    const card = screen.getByRole('region', { name: 'Turn summary' })
    expect(within(card).getByRole('list', { name: 'Changed files' })).toHaveTextContent('/repo/src/a.ts')
    expect(card).toHaveTextContent('+1 −1')
    fireEvent.click(within(card).getByRole('button', { name: 'Open Changes' }))
    expect(screen.getByRole('tab', { name: 'Changes' })).toHaveAttribute('aria-selected', 'true')
  })
})

// ── engine capabilities (Task 5.3) ──────────────────────────────────────────
//
// The plan's fixed contract: engine CAPABILITIES, not `engine === 'codex'`
// comparisons, decide which controls render. SessionBody is where the session's
// engine meets `/api/config`'s per-engine capability report.

describe('SessionBody — capability-gated surfaces', () => {
  // The two real capability sets: server/sessions/claude_driver.py
  // `ClaudeAgentDriver.capabilities` and server/codex/capabilities.py
  // `CODEX_CAPABILITIES`, as `/api/config` serialises them.
  const CLAUDE_CAPS: AgentCapabilities = {
    models: true, reasoningEffort: false, steer: false, interrupt: true, approvals: true,
    questions: true, fork: false, adopt: true, selfModelSwitch: true, subagents: true,
    attachments: true, accountRotation: true, accountSwitchNewThread: false, rewind: false, flagSettings: false, crossHostTransfer: false,
  }
  const CODEX_CAPS: AgentCapabilities = {
    models: true, reasoningEffort: true, steer: true, interrupt: true, approvals: true,
    questions: false, fork: false, adopt: false, selfModelSwitch: false, subagents: false,
    attachments: true, accountRotation: false, accountSwitchNewThread: true, rewind: false, flagSettings: false, crossHostTransfer: false,
  }

  const offer = (engine: EngineOffer['engine'], capabilities: AgentCapabilities): EngineOffer => ({
    engine, available: true, hosts: ['dobby'], unavailableReasons: {}, capabilities,
  })

  function setConfig() {
    vi.mocked(hooks.useEngineOffers).mockReturnValue([
      offer('claude_code', CLAUDE_CAPS),
      offer('codex', CODEX_CAPS),
    ])
  }

  function setSession(over: Partial<Session>) {
    vi.mocked(hooks.useSessions).mockReturnValue(
      queryResult([makeSession({ id: 's1', ...over })]),
    )
  }

  beforeEach(() => {
    Object.defineProperty(window, 'matchMedia', {
      writable: true,
      value: vi.fn().mockImplementation((query: string) => ({
        matches: false, media: query, addEventListener: vi.fn(), removeEventListener: vi.fn(),
      })),
    })
    vi.mocked(hooks.useModels).mockReturnValue(queryResult([]))
    vi.mocked(hooks.useAccounts).mockReturnValue(queryResult([]))
    setConfig()
  })

  it('hides the question panel for an engine without the questions capability', () => {
    setSession({ engine: 'codex' })
    renderBody(<SessionBody rt={makeRuntime([question('a', true)])} />)
    expect(screen.queryByTestId('pending-question-panel')).toBeNull()
  })

  it('keeps the question panel for an engine that has the capability', () => {
    setSession({ engine: 'claude_code' })
    renderBody(<SessionBody rt={makeRuntime([question('a', true)])} />)
    expect(screen.getByTestId('pending-question-panel')).toBeInTheDocument()
  })

  it('hides the parked model-approval panel for an engine without self model switching', () => {
    setSession({ engine: 'codex', pendingModel: 'gpt-5.1-codex' })
    renderBody(<SessionBody rt={makeRuntime([])} />)
    expect(screen.queryByTestId('pending-model-approval-panel')).toBeNull()
  })

  it('keeps the parked model-approval panel for Claude', () => {
    setSession({ engine: 'claude_code', pendingModel: 'fable' })
    renderBody(<SessionBody rt={makeRuntime([])} />)
    expect(screen.getByTestId('pending-model-approval-panel')).toBeInTheDocument()
  })

  it('renders the session identity (agent, runner) in the rail; no model or effort control there', async () => {
    setSession({ engine: 'codex', host: 'rocky', reasoningEffort: 'high' })
    setElementWidth(1200)
    try {
      renderBody(<SessionBody rt={{ ...makeRuntime([]), commands: [] }} />)
      const env = within(await screen.findByRole('region', { name: 'Environment' }))
      expect(env.getByTestId('env-agent')).toHaveTextContent('Codex')
      expect(env.getByTestId('env-host')).toHaveTextContent('rocky')
      // The model and effort pickers live in the composer's prompt row.
      expect(screen.queryByLabelText('Reasoning effort')).toBeNull()
      expect(screen.queryByLabelText('Select model')).toBeNull()
    } finally {
      resetElementWidth()
    }
  })

  it('renders a Codex approval through the existing pending-permission UX', () => {
    // A Codex approval request is normalised to the SAME permission event as a
    // Claude one — tool "Bash" with {command, cwd}
    // (server/codex/driver.py `_approval_shape`) — so it must render in the
    // pinned panel with no Codex-specific card. The decisions offered are the
    // ViberPit triple allow / deny / always, which the Codex driver relays as
    // the app-server's own `accept` / `decline` / `acceptForSession`
    // (server/codex/schema.py COMMAND_APPROVAL_DECISIONS). `cancel` is in that
    // wire vocabulary but is never offered: ViberPit only ever relays a human
    // decision, and the driver has no path that emits it.
    setSession({ engine: 'codex' })
    const rt = makeRuntime([{
      kind: 'permission', id: 'p1', permId: 'p1', tool: 'Bash', toolKind: 'bash',
      input: { command: 'pytest -q', cwd: '/srv/repo' }, plan: false,
    }])
    rt.mode = 'auto'
    renderBody(<SessionBody rt={rt} />)
    expect(screen.getByTestId('pending-permission-panel')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /^Allow once — Bash: pytest -q$/ })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /^Deny — Bash: pytest -q$/ })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /^Allow for this session — Bash: pytest -q$/ }))
    expect(rt.onDecision).toHaveBeenCalledWith('p1', 'always')
  })

  it('a reconnect replay does not resurrect an already-resolved approval', () => {
    // The reattach path replays the open turn (`replayReset` + the ring), which
    // re-emits the permissionRequest of a request the user already answered.
    // Reduced through the real reducer, the replayed pair must leave NOTHING
    // pinned — a resurrected card is a prompt whose decision the daemon has
    // already consumed, so pressing it does nothing.
    const perm: SessionEvent = {
      type: 'permissionRequest', permId: 'p1', turnId: 't1', tool: 'Bash',
      toolKind: 'bash', input: { command: 'rm -rf build', cwd: '/srv/repo' }, plan: false,
    }
    const resolved: SessionEvent = {
      type: 'permissionResolved', permId: 'p1', turnId: 't1', allowed: true,
    }
    const events: SessionEvent[] = [
      { type: 'turnStart', turnId: 't1' },
      perm,
      resolved,
      // …reconnect: the server replays the turn from its ring.
      { type: 'replayReset' },
      { type: 'turnStart', turnId: 't1' },
      perm,
      resolved,
      { type: 'replayComplete' },
    ]
    const state = events.reduce(transcriptReducer, initialTranscript)
    expect(state.turns.flatMap((t) => t.blocks).filter((b) => b.kind === 'permission')).toEqual([])

    const rt = makeRuntime([])
    rt.state.turns = state.turns
    renderBody(<SessionBody rt={rt} />)
    expect(screen.queryByTestId('pending-permission-panel')).toBeNull()
  })

  it('leaves every surface in place while the capability report is still loading', () => {
    // An unanswered config must never REMOVE a control that works today.
    vi.mocked(hooks.useEngineOffers).mockReturnValue([])
    setSession({ engine: 'claude_code', pendingModel: 'fable' })
    renderBody(<SessionBody rt={makeRuntime([question('a', true)])} />)
    expect(screen.getByTestId('pending-question-panel')).toBeInTheDocument()
    expect(screen.getByTestId('pending-model-approval-panel')).toBeInTheDocument()
  })
})
