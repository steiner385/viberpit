/**
 * Task 12b: Conversation|Browser tab strip integration tests.
 * The Browser tab is listed for a session with a detected dev server (D-18).
 */

import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, it, expect, vi, beforeEach, onTestFinished } from 'vitest'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { SessionBody } from './SessionBody'
import type { SessionRuntime } from '@/session/useSessionRuntime'
import { EMPTY_BACKGROUND_WORK_VIEW } from '@/session/selectors'
import { setElementWidth, resetElementWidth } from '@/test/elementWidth'

function makeQueryClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } })
}

function renderWithQuery(ui: React.ReactElement, path = '/sessions/s1') {
  return render(
    <QueryClientProvider client={makeQueryClient()}>
      <MemoryRouter initialEntries={[path]}>{ui}</MemoryRouter>
    </QueryClientProvider>,
  )
}

// Stub the Browser tab's panel: its dev-server list is covered by its own tests.
vi.mock('@/features/sessions/browser/DevServersTab', () => ({
  DevServersTab: ({ sessionId }: { sessionId: string }) => (
    <div data-testid="browser-tab-stub">BrowserTab:{sessionId}</div>
  ),
}))

// Dev-server presence (D-18): its own module, off `@/api/hooks`. Default none.
type DevServersHook = typeof import('@/api/devServers').useSessionDevServers
const NO_SERVERS = { servers: null, refetch: () => {} }
const devServersHook = vi.fn<DevServersHook>(() => NO_SERVERS)
vi.mock('@/api/devServers', () => ({
  useSessionDevServers: (...args: Parameters<DevServersHook>) => devServersHook(...args),
}))

// Stub the hooks so SessionBody's query calls return safe empty data
// without firing real fetch requests (which would conflict with the spied fetch).
vi.mock('@/api/hooks', () => ({
  // Rail cards (SessionBody → SessionRail): MCP list, rules, account pin.
  useSessionMcp: vi.fn(() => ({ data: undefined })),
  usePermissionRules: vi.fn(() => ({ data: [] })),
  useMemoryFile: vi.fn(() => ({ data: undefined })),
  useRevokePermissionRule: vi.fn(() => ({ mutateAsync: vi.fn(), isPending: false })),
  useReconnectSessionMcp: vi.fn(() => ({ mutate: vi.fn(), isPending: false, isError: false, error: null })),
  useModels: () => ({ data: [] }),
  useAccounts: () => ({ data: [] }),
  useSessions: () => ({ data: [] }),
  // Engine capabilities (SessionBody gates Claude-only surfaces on them).
  useEngineOffers: vi.fn(() => []),
  // Capability gate for engine-conditional controls; undefined = "unknown",
  // which every gate reads as "capability present".
  useEngineCapabilities: vi.fn(() => undefined),
  useSessionsViewing: vi.fn(),
  useModelApproval: vi.fn(() => ({ mutate: vi.fn() })),
  useResolveSuspectedComplete: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  useMarkSessionViewed: vi.fn(() => ({ mutate: vi.fn() })),
  // The worktree diff summary (SessionBody's Changes tab, SessionHeader's +N −M chip).
  useSessionDiff: vi.fn(() => ({ data: undefined })),
  useSetAccountPin: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  useSetPrAutofix: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  useAddCopilotAccount: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  useCopilotAddStatus: vi.fn(() => ({ data: undefined, isLoading: false })),
  useCancelCopilotAdd: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  useAssessDispatch: vi.fn(() => ({ assess: vi.fn() })),
}))

function makeRuntime(): SessionRuntime {
  return {
    sessionId: 's1',
    state: {
      turns: [],
      openBlockId: null,
      status: { state: 'idle', count: 0 },
      title: null, model: null, usage: null,
      replaying: false, error: null, queued: [], rotations: [], latestSuggestions: [],
      subAgents: [],
    },
    mode: 'interactive',
    toolDetailMode: 'auto',
    toggleToolDetail: vi.fn(),
    connectionState: 'connected',
    title: 'Test', account: 'acct', quota: null, contextPct: null, subAgents: [],
    commands: [], backgroundWork: EMPTY_BACKGROUND_WORK_VIEW,
    hasOpenAction: false,
    armedQuestionId: null, chatArmed: false,
    onDecision: vi.fn(), onAnswer: vi.fn(), onChat: vi.fn(), onPrompt: vi.fn(),
    onInterrupt: vi.fn(), onSetMode: vi.fn(), onCancelQueued: vi.fn(),
  } as unknown as SessionRuntime
}

describe('SessionBody — Browser tab gating', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    devServersHook.mockReturnValue(NO_SERVERS)
  })

  const ONE_SERVER = {
    servers: [{ port: 5173, address: '127.0.0.1', bind: 'loopback' as const, pid: 1, label: 'vite', open: { kind: 'local-link' as const, url: 'http://127.0.0.1:5173/' } }],
    refetch: () => {},
  }

  it('lists the Browser tab for a session with a detected dev server', async () => {
    devServersHook.mockReturnValue(ONE_SERVER)
    renderWithQuery(<SessionBody rt={makeRuntime()} />)
    expect(await screen.findByRole('tab', { name: /browser/i })).toBeInTheDocument()
  })

  it('renders the Browser tab panel when the Browser tab is clicked', async () => {
    devServersHook.mockReturnValue(ONE_SERVER)
    renderWithQuery(<SessionBody rt={makeRuntime()} />)
    await userEvent.click(await screen.findByRole('tab', { name: /browser/i }))
    // The panel is loaded lazily (#1411), so it arrives a microtask after the click.
    expect(await screen.findByTestId('browser-tab-stub')).toBeInTheDocument()
  })

  it('hides the Browser tab when no dev server is detected', async () => {
    renderWithQuery(<SessionBody rt={makeRuntime()} />)
    await waitFor(() => expect(screen.queryByRole('tab', { name: /browser/i })).toBeNull())
  })

  // On a wide pane (no Details tab) the conversation alone has no strip.
  it('conversation container has no role=tabpanel when no dev server is detected', async () => {
    setElementWidth(1200)
    onTestFinished(resetElementWidth)
    renderWithQuery(<SessionBody rt={makeRuntime()} />)
    await waitFor(() => expect(screen.queryByRole('tab', { name: /browser/i })).toBeNull())
    // The conversation container must NOT carry tab ARIA (dangling reference)
    expect(screen.queryByRole('tabpanel')).toBeNull()
  })

  it('the strip is the shared Tabs primitive: roving tabindex, ?view=browser deep-links', async () => {
    devServersHook.mockReturnValue(ONE_SERVER)
    renderWithQuery(<SessionBody rt={makeRuntime()} />, '/sessions/s1?view=browser')
    await waitFor(() => expect(screen.getByRole('tab', { name: /browser/i })).toHaveAttribute('aria-selected', 'true'))
    expect(screen.getByRole('tab', { name: /conversation/i })).toHaveAttribute('tabindex', '-1')
    expect(screen.getByTestId('browser-tab-stub')).toBeInTheDocument()
  })

  it('?view=browser is ignored while no dev server is detected', async () => {
    renderWithQuery(<SessionBody rt={makeRuntime()} />, '/sessions/s1?view=browser')
    await waitFor(() => expect(screen.queryByRole('tab', { name: /browser/i })).toBeNull())
    expect(screen.queryByTestId('browser-tab-stub')).toBeNull()
  })

  it('polls the dev servers while the Browser view is asked for (D-18)', async () => {
    devServersHook.mockReturnValue(ONE_SERVER)
    renderWithQuery(<SessionBody rt={makeRuntime()} />, '/sessions/s1?view=browser')
    expect(await screen.findByTestId('browser-tab-stub')).toBeInTheDocument()
    expect(devServersHook).toHaveBeenLastCalledWith('s1', false, true)
  })
})
