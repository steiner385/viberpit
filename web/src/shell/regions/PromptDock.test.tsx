// PromptDock — the `app.dock` region.
//
// ## What this file has to prove, and why it is mounted the hard way
//
// The dock's whole job is a branch: `SessionComposer` when a session is open,
// `DispatchBar` when none is. The two halves are not interchangeable —
// `SessionComposer` reads `useSessionRuntimeContext()`, which THROWS outside a
// provider. So the branch is not a cosmetic choice; getting it wrong takes the
// route down.
//
// That is why nothing here stubs `useSessionRuntimeContext`. The dock is mounted
// through the REAL `PageHost`, exactly as `AppShell` will mount it, so the
// provider is genuinely present on `/sessions/:id` and genuinely absent on
// `/sessions`. A pass-through mock of the context would make every assertion
// below pass no matter which branch the dock chose — Task 11 refused that same
// shortcut for the same reason.
//
// Only the two real external edges are faked: `@/api/client`'s `api` (jsdom has
// no daemon, and the POST body is what pins DEC-2) and `@/ws/client`'s socket
// (the pattern `SessionRuntimeProvider.test.tsx` and `PageHost.test.tsx` use).
// Every hook — `useCreateSession`, `useFleetHosts`, `useSessionListState`,
// `useSessionRuntime` — is the real one.
//
// ## DEC-2
//
// The fleet-host Runner picker was phone-only: `Dashboard` fetched the hosts and
// passed them to `DispatchBar`; `DesktopShell.handleDispatch` had no `host` in
// its parameter type at all. One dock means one `DispatchBar`, so desktop gains
// it. Two tests pin it end to end — the dropdown is rendered from the ENABLED
// hosts, and the chosen host reaches the `POST /sessions` body — so it cannot
// quietly regress to phone-only.
//
// ## Scope note on axe
//
// jsdom applies no stylesheet, so the axe pass here covers roles, names and ARIA
// wiring ONLY. Its `color-contrast` rule always returns `incomplete` and
// `toHaveNoViolations()` inspects `violations` alone — a green assertion is NOT
// evidence of adequate contrast. Contrast is checked separately by
// src/__tests__/contrast.test.ts against the tokens in index.css.
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { axe, toHaveNoViolations } from 'jest-axe'
import { createMemoryRouter, RouterProvider, useLocation, useNavigate } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

expect.extend(toHaveNoViolations)

import type { EngineOffer, ModelOption, PromptTemplate, Session, SessionPreset } from '@/api/types'
import type { GithubRepo } from '@/api/hooks'
import type { FleetHost } from '@/api/fleet'
import { account, fleetHost, githubRepo, session as makeSession } from '@/test/factories'

// ── typed factories (R10: real values, never `as unknown as T`) ───────────────
// `session`, `account` and `fleetHost` come from @/test/factories; this suite's
// only local default is the session id it navigates to.

const session = (over: Partial<Session> = {}): Session => makeSession({ id: 'a', ...over })

const repo = (over: Partial<GithubRepo> = {}): GithubRepo => githubRepo(over)

function model(over: Partial<ModelOption> = {}): ModelOption {
  return { id: 'opus', label: 'Opus', ...over }
}

// ── the fake daemon ──────────────────────────────────────────────────────────
//
// Reassigned per test; read at request time, never at mock-factory time.

let SESSIONS: Session[] = []
let HOSTS: FleetHost[] = []
let REPOS: GithubRepo[] = []
let MODELS: ModelOption[] = []
/** Keyed by the exact `/models…` URL, so an engine/account-scoped fetch can be
 *  told apart from the legacy Claude one. */
let MODELS_BY_URL: Record<string, ModelOption[]> = {}
let ENGINES: EngineOffer[] = []
let PRESETS: SessionPreset[] = []
let TEMPLATES: PromptTemplate[] = []
/** The accounts the shell hands the dock (it already holds them for the list). */
let ACCOUNTS = [account()]
/** Resolves the next `POST /sessions`; a test may swap in a rejection. */
let POST_SESSIONS: (body: unknown) => Promise<unknown> = async () => session({ id: 'new-1' })

const posted: { path: string; body: unknown }[] = []
const fetched: string[] = []

const fakeGet = vi.fn(async (path: string): Promise<unknown> => {
  fetched.push(path)
  if (path === '/sessions') return SESSIONS
  if (path === '/fleet/hosts') return { hosts: HOSTS }
  if (path === '/github/repos') return REPOS
  if (path === '/models') return MODELS
  if (path.startsWith('/models?')) return MODELS_BY_URL[path] ?? []
  if (path === '/accounts') return [account()]
  if (path === '/presets') return PRESETS
  if (path === '/templates') return TEMPLATES
  if (path === '/config') {
    return { repoRoot: '/repos', adoptionEnabled: false, engines: ENGINES }
  }
  return {}
})

const fakePost = vi.fn(async (path: string, body?: unknown): Promise<unknown> => {
  posted.push({ path, body })
  if (path === '/sessions') return POST_SESSIONS(body)
  return {}
})

vi.mock('@/shell/notify', async () => (await import('@/test/mockNotify')).notifyModuleMock())
import { notify } from '@/shell/notify'

// `ApiRequestError` stays REAL: the 409 branch below narrows on `err.status`,
// and a stubbed error class would let a broken narrowing pass.
vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return {
    ...actual,
    api: {
      get: (path: string) => fakeGet(path),
      post: (path: string, body?: unknown) => fakePost(path, body),
      put: vi.fn(),
      patch: vi.fn(),
      del: vi.fn(),
    },
  }
})

// The websocket is the only genuinely external edge of the REAL runtime provider.
vi.mock('@/ws/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/ws/client')>()
  return {
    ...actual,
    useSessionSocket: () => ({
      attach: vi.fn(), detach: vi.fn(), interrupt: vi.fn(), prompt: vi.fn(),
      sendInterrupt: vi.fn(), permissionResponse: vi.fn(), answerQuestion: vi.fn(),
      setPermissionMode: vi.fn(), cancelQueued: vi.fn(), command: vi.fn(),
      activity: vi.fn(), on: vi.fn(), off: vi.fn(),
      connectionState: 'connected' as const, socket: null,
    }),
  }
})

import { ApiRequestError } from '@/api/client'
import { useSessionListState } from '@/features/sessions/useSessionListState'
import { PageHost } from './PageHost'
import { PromptDock } from './PromptDock'
import type { DispatchRequest } from '@/features/sessions/list/DispatchBar'

// ── harness ──────────────────────────────────────────────────────────────────

const noop = () => {}

interface HarnessOpts {
  onEnterList?: () => void
  onShowHelp?: () => void
  onAllLimited?: (earliestReset: string | null) => void
  dispatchRequest?: DispatchRequest | null
}

/** Mounts the dock the way `AppShell` will: through `PageHost`'s `dock` slot,
 *  with the list state owned above the region (shared with `ContextList`). */
function Layout(opts: HarnessOpts) {
  const list = useSessionListState(SESSIONS)
  return (
    <div>
      <Where />
      <GoTo to="/sessions/b" />
      <GoTo to="/sessions" />
      {/* `DispatchBar`'s aria-controls points at the list column's listbox, which
          lives in `ContextList` — a different region, deliberately not mounted
          here. Standing it in keeps the axe pass about the dock rather than
          about the harness. */}
      <div id="session-listbox" />
      <PageHost
        dock={
          <PromptDock
            list={list}
            accounts={ACCOUNTS}
            onEnterList={opts.onEnterList ?? noop}
            onShowHelp={opts.onShowHelp ?? noop}
            onAllLimited={opts.onAllLimited ?? noop}
            dispatchRequest={opts.dispatchRequest}
          />
        }
      />
    </div>
  )
}

/** Navigates for real — a route change, not a re-render of the tree. */
function GoTo({ to }: { to: string }) {
  const navigate = useNavigate()
  return <button type="button" onClick={() => navigate(to)}>{`go ${to}`}</button>
}

/** Surfaces the live location so navigation is asserted on the router, not on a spy. */
function Where() {
  const { pathname, state } = useLocation()
  const prompt =
    typeof state === 'object' && state !== null && 'initialPrompt' in state
      ? String((state as { initialPrompt?: unknown }).initialPrompt)
      : ''
  return <div data-testid="where">{`${pathname}|${prompt}`}</div>
}

function Page({ name }: { name: string }) {
  return <div data-testid={`page-${name}`}>{name}</div>
}

function renderAt(pathname: string, opts: HarnessOpts = {}) {
  const router = createMemoryRouter(
    [
      {
        element: <Layout {...opts} />,
        children: [
          { path: '/sessions', element: <Page name="list" /> },
          { path: '/sessions/:id', element: <Page name="session" /> },
          { path: '/pipeline', element: <Page name="pipeline" /> },
        ],
      },
    ],
    { initialEntries: [pathname] },
  )
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  )
}

const dockNode = () => document.querySelector('[data-region="app.dock"]')
/** `DispatchBar`'s prompt — the new-session half. */
const dispatchPrompt = () => screen.queryByLabelText('New session prompt')
/** `Composer`'s prompt — the live-session half. */
const composerPrompt = () => screen.queryByLabelText('Message')

beforeEach(() => {
  SESSIONS = [session({ id: 'a', name: 'First' }), session({ id: 'b', name: 'Second' })]
  HOSTS = [fleetHost({ name: 'edge' }), fleetHost({ name: 'rocky' })]
  REPOS = [repo()]
  MODELS = [model()]
  MODELS_BY_URL = {}
  ENGINES = []
  PRESETS = []
  TEMPLATES = []
  ACCOUNTS = [account()]
  POST_SESSIONS = async () => session({ id: 'new-1' })
  posted.length = 0
  fetched.length = 0
  localStorage.clear()
  vi.clearAllMocks()
})

// ── the Agent selector, end to end ───────────────────────────────────────────

/** `/api/config`'s per-engine offer, as `_engine_offers` builds it. */
function engineOffer(over: Partial<EngineOffer> = {}): EngineOffer {
  return {
    engine: 'claude_code',
    available: true,
    hosts: ['edge'],
    unavailableReasons: {},
    blockedReason: null,
    capabilities: {
      models: true, reasoningEffort: false, steer: true, interrupt: true,
      approvals: true, questions: true, fork: true, adopt: true,
      selfModelSwitch: true, subagents: true, attachments: true, accountRotation: true,
      accountSwitchNewThread: true, rewind: false, flagSettings: false, crossHostTransfer: false,
    },
    ...over,
  }
}

describe('PromptDock — the engine-aware launch path', () => {
  it('shows no Agent selector on an edge that offers one engine', async () => {
    renderAt('/sessions')
    await screen.findByLabelText('Repository')
    expect(screen.queryByLabelText('Agent')).not.toBeInTheDocument()
  })

  it('offers the engines /api/config reports, and threads the pick into POST /sessions', async () => {
    const user = userEvent.setup()
    ENGINES = [
      engineOffer(),
      engineOffer({ engine: 'codex', capabilities: { ...engineOffer().capabilities, reasoningEffort: true } }),
    ]
    ACCOUNTS = [account(), account({ name: 'chatgpt', engine: 'codex', provider: 'openai' })]
    MODELS_BY_URL['/models?engine=codex&account=chatgpt'] = [{
      id: 'gpt-5-codex', label: 'GPT-5 Codex',
      reasoningEfforts: ['low', 'high'], defaultReasoningEffort: 'high',
    }]
    renderAt('/sessions')

    const agent = await screen.findByLabelText('Agent')
    await user.selectOptions(agent, 'codex')
    // The dock only fetches the Codex list once an account narrows it — the
    // account-less request is the server's 400.
    expect(fetched).not.toContain('/models?engine=codex&account=')

    await user.selectOptions(screen.getByLabelText('Account'), 'chatgpt')
    await waitFor(() =>
      expect(fetched).toContain('/models?engine=codex&account=chatgpt'))
    await screen.findByRole('option', { name: 'GPT-5 Codex' })
    await user.selectOptions(screen.getByLabelText('Model'), 'gpt-5-codex')

    await user.type(screen.getByLabelText('New session prompt'), 'ship it')
    await user.keyboard('{Enter}')

    await waitFor(() => expect(posted).toHaveLength(1))
    expect(posted[0].body).toMatchObject({
      engine: 'codex', account: 'chatgpt', model: 'gpt-5-codex', reasoningEffort: 'high',
    })
  })

  it('threads the per-session Autopilot / Auto-archive opt-outs into POST /sessions', async () => {
    const user = userEvent.setup()
    renderAt('/sessions')
    await screen.findByLabelText('Repository')
    await user.click(screen.getByLabelText('Autopilot'))
    await user.click(screen.getByLabelText('Auto-archive'))
    await user.type(screen.getByLabelText('New session prompt'), 'ship it')
    await user.keyboard('{Enter}')

    await waitFor(() => expect(posted).toHaveLength(1))
    expect(posted[0].body).toMatchObject({ autopilot: false, autoArchive: false })
  })

  it('sends the toggles as governed (true) when the user leaves them alone', async () => {
    const user = userEvent.setup()
    renderAt('/sessions')
    await screen.findByLabelText('Repository')
    await user.type(screen.getByLabelText('New session prompt'), 'ship it')
    await user.keyboard('{Enter}')

    await waitFor(() => expect(posted).toHaveLength(1))
    expect(posted[0].body).toMatchObject({ autopilot: true, autoArchive: true })
  })

  it('says why a Codex launch had no runner, instead of the usage banner', async () => {
    const user = userEvent.setup()
    const onAllLimited = vi.fn()
    POST_SESSIONS = async () => {
      throw new ApiRequestError(409, {
        error: {
          code: 'no_engine_host_available',
          message: 'no healthy host can run engine codex (rocky: binary_not_found)',
          engine: 'codex',
          hostReasons: { rocky: 'binary_not_found' },
        },
      })
    }
    renderAt('/sessions', { onAllLimited })

    await user.type(await screen.findByLabelText('New session prompt'), 'go')
    await user.keyboard('{Enter}')

    expect(await screen.findByRole('alert')).toHaveTextContent(/no healthy host can run engine codex/)
    expect(onAllLimited).not.toHaveBeenCalled()
  })
})

// ── the region marker ────────────────────────────────────────────────────────

describe('PromptDock — the app.dock region', () => {
  it('marks itself as app.dock, exactly once, in both branches', async () => {
    const { unmount } = renderAt('/sessions')
    expect(document.querySelectorAll('[data-region="app.dock"]')).toHaveLength(1)
    unmount()

    renderAt('/sessions/a')
    await screen.findByLabelText('Message')
    expect(document.querySelectorAll('[data-region="app.dock"]')).toHaveLength(1)
  })

  it('sits inside app.main, so the composer shares the transcript runtime', async () => {
    renderAt('/sessions/a')
    await screen.findByLabelText('Message')
    expect(document.querySelector('[data-region="app.main"]')).toContainElement(
      dockNode() as HTMLElement,
    )
  })

  it('has no axe violations (roles/names only — jsdom has no stylesheet)', async () => {
    const { container } = renderAt('/sessions')
    expect(await axe(container)).toHaveNoViolations()
  })
})

// ── the branch ───────────────────────────────────────────────────────────────

describe('PromptDock — DispatchBar vs SessionComposer', () => {
  it('renders the DispatchBar, and no composer, when no session is open', () => {
    renderAt('/sessions')
    expect(dispatchPrompt()).toBeInTheDocument()
    expect(composerPrompt()).not.toBeInTheDocument()
  })

  it('renders the SessionComposer, and no DispatchBar, when a session is open', async () => {
    renderAt('/sessions/a')
    // The composer only renders at all because `useSessionRuntimeContext()` found
    // the provider `PageHost` mounts. Nothing here stubs that hook, so this
    // assertion fails loudly — with the provider's own throw — if the dock ever
    // picks the composer branch on a route that has no runtime.
    expect(await screen.findByLabelText('Message')).toBeInTheDocument()
    expect(dispatchPrompt()).not.toBeInTheDocument()
  })

  it('swaps branches in both directions as the route changes', async () => {
    const user = userEvent.setup()
    renderAt('/sessions')
    expect(dispatchPrompt()).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'go /sessions/b' }))
    expect(await screen.findByLabelText('Message')).toBeInTheDocument()
    expect(dispatchPrompt()).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'go /sessions' }))
    expect(await screen.findByLabelText('New session prompt')).toBeInTheDocument()
    expect(composerPrompt()).not.toBeInTheDocument()
  })
})

// ── DEC-2: the fleet-host picker is no longer phone-only ─────────────────────

describe('PromptDock — the Runner picker (DEC-2)', () => {
  it('offers the enabled fleet hosts, wherever the dock is mounted', async () => {
    HOSTS = [fleetHost({ name: 'edge' }), fleetHost({ name: 'rocky' })]
    renderAt('/sessions')
    const runner = await screen.findByLabelText('Runner')
    expect(
      Array.from(runner.querySelectorAll('option')).map((o) => o.textContent),
    ).toEqual(['Auto', 'edge', 'rocky'])
  })

  it('leaves out hosts that are disabled', async () => {
    HOSTS = [fleetHost({ name: 'edge' }), fleetHost({ name: 'rocky', enabled: false })]
    renderAt('/sessions')
    const runner = await screen.findByLabelText('Runner')
    const names = Array.from(runner.querySelectorAll('option')).map((o) => o.textContent)
    expect(names).toContain('edge')
    expect(names).not.toContain('rocky')
  })

  it('shows no Runner dropdown when the fleet has no enabled hosts', async () => {
    HOSTS = []
    renderAt('/sessions')
    await screen.findByLabelText('Repository')
    expect(screen.queryByLabelText('Runner')).not.toBeInTheDocument()
  })

  it('threads the chosen host into POST /sessions', async () => {
    const user = userEvent.setup()
    renderAt('/sessions')
    const runner = await screen.findByLabelText('Runner')

    await user.selectOptions(runner, 'rocky')
    await user.type(screen.getByLabelText('New session prompt'), 'ship it')
    await user.keyboard('{Enter}')

    await waitFor(() => expect(posted).toHaveLength(1))
    expect(posted[0].path).toBe('/sessions')
    expect(posted[0].body).toMatchObject({ initialPrompt: 'ship it', host: 'rocky' })
  })

  it('sends no host when the runner is left on Auto', async () => {
    const user = userEvent.setup()
    renderAt('/sessions')
    await screen.findByLabelText('Runner')

    await user.type(screen.getByLabelText('New session prompt'), 'ship it')
    await user.keyboard('{Enter}')

    await waitFor(() => expect(posted).toHaveLength(1))
    expect((posted[0].body as { host?: unknown }).host).toBeUndefined()
  })
})

// ── dispatch ─────────────────────────────────────────────────────────────────

describe('PromptDock — dispatch', () => {
  it('opens the created session and seeds the prompt through router state', async () => {
    const user = userEvent.setup()
    POST_SESSIONS = async () => session({ id: 'new-1' })
    renderAt('/sessions')

    await user.type(await screen.findByLabelText('New session prompt'), 'fix the bug')
    await user.keyboard('{Enter}')

    await waitFor(() =>
      expect(screen.getByTestId('where')).toHaveTextContent('/sessions/new-1|fix the bug'),
    )
  })

  it("carries the repo's default branch, the way both shells did", async () => {
    const user = userEvent.setup()
    REPOS = [repo({ nameWithOwner: 'acme/api', defaultBranch: 'trunk' })]
    renderAt('/sessions')

    await screen.findByRole('option', { name: 'acme/api' })
    await user.selectOptions(screen.getByLabelText('Repository'), 'acme/api')
    await user.type(screen.getByLabelText('New session prompt'), 'go')
    await user.keyboard('{Enter}')

    await waitFor(() => expect(posted).toHaveLength(1))
    expect(posted[0].body).toMatchObject({ repo: 'acme/api', branch: 'trunk' })
  })

  it('carries the branch chosen from ⌘K instead of the default (D-19)', async () => {
    const user = userEvent.setup()
    REPOS = [repo({ nameWithOwner: 'acme/api', defaultBranch: 'trunk' })]
    renderAt('/sessions', { dispatchRequest: { kind: 'branch', repo: 'acme/api', branch: 'feat/login' } })

    await screen.findByText('Branch: feat/login')
    await user.type(screen.getByLabelText('New session prompt'), 'go')
    await user.keyboard('{Enter}')

    await waitFor(() => expect(posted).toHaveLength(1))
    expect(posted[0].body).toMatchObject({ repo: 'acme/api', branch: 'feat/login' })
  })

  it('says inline why a chosen branch could not be checked out (409 branch_switch_failed)', async () => {
    const user = userEvent.setup()
    REPOS = [repo({ nameWithOwner: 'acme/api', defaultBranch: 'trunk' })]
    POST_SESSIONS = async () => {
      throw new ApiRequestError(409, {
        error: { code: 'branch_switch_failed', message: "branch 'feat/login' is already checked out" },
      })
    }
    renderAt('/sessions', { dispatchRequest: { kind: 'branch', repo: 'acme/api', branch: 'feat/login' } })

    await screen.findByText('Branch: feat/login')
    await user.type(screen.getByLabelText('New session prompt'), 'go')
    await user.keyboard('{Enter}')

    expect(await screen.findByRole('alert')).toHaveTextContent("branch 'feat/login' is already checked out")
    // The draft and the chip stay for a retry or another pick.
    expect(screen.getByLabelText('New session prompt')).toHaveValue('go')
    expect(screen.getByText('Branch: feat/login')).toBeInTheDocument()
  })

  it('hands a 409 "all accounts limited" reset time to the shell banner', async () => {
    const user = userEvent.setup()
    const onAllLimited = vi.fn()
    POST_SESSIONS = async () => {
      throw new ApiRequestError(409, {
        error: { code: 'all_accounts_limited' },
        earliestReset: '2026-09-03T18:00:00Z',
      })
    }
    renderAt('/sessions', { onAllLimited })

    await user.type(await screen.findByLabelText('New session prompt'), 'go')
    await user.keyboard('{Enter}')

    // DesktopShell had this branch and Dashboard did not — the union keeps it,
    // so the phone layout gains the banner instead of silently swallowing 409.
    await waitFor(() => expect(onAllLimited).toHaveBeenCalledWith('2026-09-03T18:00:00Z'))
  })

  it('also says "all accounts limited" inline in the bar — the banner may be cleared the same render', async () => {
    const user = userEvent.setup()
    POST_SESSIONS = async () => {
      throw new ApiRequestError(409, {
        error: { code: 'all_accounts_limited' },
        earliestReset: '2026-09-03T18:00:00Z',
      })
    }
    renderAt('/sessions', { onAllLimited: vi.fn() })

    await user.type(await screen.findByLabelText('New session prompt'), 'go')
    await user.keyboard('{Enter}')

    expect(await screen.findByRole('alert')).toHaveTextContent(/usage limit/)
  })

  it('toasts why a queued session is waiting', async () => {
    const user = userEvent.setup()
    vi.mocked(notify.info).mockClear()
    POST_SESSIONS = async () =>
      session({
        id: 'q-1',
        status: 'queued',
        queueStallReason: { code: 'account_limited', message: 'M' },
      })
    renderAt('/sessions')

    await user.type(await screen.findByLabelText('New session prompt'), 'go')
    await user.keyboard('{Enter}')

    await waitFor(() =>
      expect(notify.info).toHaveBeenCalledWith(expect.stringMatching(/Queued.*M/)),
    )
  })

  it('pills the fail-open "could not verify usage" warning so it is noticed at start time', async () => {
    const user = userEvent.setup()
    vi.mocked(notify.warning).mockClear()
    POST_SESSIONS = async () => session({ id: 'u-1', usageUnverified: true })
    renderAt('/sessions')

    await user.type(await screen.findByLabelText('New session prompt'), 'go')
    await user.keyboard('{Enter}')

    await waitFor(() =>
      expect(notify.warning).toHaveBeenCalledWith(expect.stringMatching(/verify account usage/), { pill: true }),
    )
  })

  it('keeps the draft when creation fails, and says why inline in the bar', async () => {
    const user = userEvent.setup()
    POST_SESSIONS = async () => {
      throw new ApiRequestError(500, { detail: { message: 'daemon is draining' } })
    }
    renderAt('/sessions')

    const prompt = await screen.findByLabelText('New session prompt')
    await user.type(prompt, 'retry me')
    await user.keyboard('{Enter}')

    await waitFor(() => expect(posted).toHaveLength(1))
    expect(prompt).toHaveValue('retry me')
    // `useCreateSession` opts out of the global toast — this line is the only
    // place the failure reaches the user, so it must be in the bar itself.
    expect(await screen.findByRole('alert')).toHaveTextContent('daemon is draining')
  })

  it('says "no usable accounts" inline in the bar — not a toast, not the limit banner', async () => {
    const user = userEvent.setup()
    const onAllLimited = vi.fn()
    POST_SESSIONS = async () => {
      throw new ApiRequestError(409, { error: { code: 'accounts_need_reauth' } })
    }
    renderAt('/sessions', { onAllLimited })

    await user.type(await screen.findByLabelText('New session prompt'), 'go')
    await user.keyboard('{Enter}')

    expect(await screen.findByRole('alert')).toHaveTextContent(/re-authenticate/)
    expect(onAllLimited).not.toHaveBeenCalled()
  })
})

// ── presets and templates in the + menu (D-14) ───────────────────────────────

function preset(over: Partial<SessionPreset> = {}): SessionPreset {
  return {
    id: 'p1', name: 'Bug bash', repo: null, account: null, model: null, permissionMode: 'plan',
    initialPrompt: null, branchStrategy: null, permissionProfileId: null, createdAt: null, updatedAt: null,
    ...over,
  }
}

async function pickPreset(user: ReturnType<typeof userEvent.setup>, name: string) {
  await user.click(await screen.findByRole('button', { name: 'Add' }))
  await user.click(screen.getByRole('menuitem', { name: /Presets/ }))
  await user.click(await screen.findByRole('menuitem', { name: new RegExp(name) }))
}

describe('PromptDock — presets and templates (D-14)', () => {
  // The bar sends what it shows, field by field — never `presetId`, which would
  // let the server fill anything the bar left absent from the preset.
  it('sends the preset as explicit fields — its permission fields included — and no presetId', async () => {
    const user = userEvent.setup()
    PRESETS = [preset({ permissionMode: 'plan', permissionProfileId: 'prof-1' })]
    renderAt('/sessions')
    await pickPreset(user, 'Bug bash')
    await user.type(screen.getByLabelText('New session prompt'), 'go')
    await user.keyboard('{Enter}')
    await waitFor(() => expect(posted).toHaveLength(1))
    expect(posted[0].body).toMatchObject({ initialPrompt: 'go', permissionMode: 'plan', permissionProfileId: 'prof-1' })
    expect(posted[0].body).not.toHaveProperty('presetId')
  })

  it('an unavailable preset account is not sent — and no presetId lets the server fill it', async () => {
    const user = userEvent.setup()
    PRESETS = [preset({ account: 'gone' })]
    renderAt('/sessions')
    await pickPreset(user, 'Bug bash')
    expect(screen.getByText('preset account unavailable', { exact: false })).toBeInTheDocument()
    await user.type(screen.getByLabelText('New session prompt'), 'go')
    await user.keyboard('{Enter}')
    await waitFor(() => expect(posted).toHaveLength(1))
    // Undefined is dropped from the JSON body: no account reaches the server.
    expect((posted[0].body as { account?: string }).account).toBeUndefined()
    expect(posted[0].body).not.toHaveProperty('presetId')
  })

  it('a preset repo the user then cleared sends no repo', async () => {
    const user = userEvent.setup()
    PRESETS = [preset({ repo: 'acme/api' })]
    renderAt('/sessions')
    await pickPreset(user, 'Bug bash')
    expect(screen.getByLabelText('Repository')).toHaveValue('acme/api')
    await user.selectOptions(screen.getByLabelText('Repository'), '')
    await user.type(screen.getByLabelText('New session prompt'), 'go')
    await user.keyboard('{Enter}')
    await waitFor(() => expect(posted).toHaveLength(1))
    expect((posted[0].body as { repo?: string }).repo).toBeUndefined()
    expect(posted[0].body).not.toHaveProperty('presetId')
  })

  it('sends no presetId when none is chosen', async () => {
    const user = userEvent.setup()
    renderAt('/sessions')
    await user.type(await screen.findByLabelText('New session prompt'), 'go')
    await user.keyboard('{Enter}')
    await waitFor(() => expect(posted).toHaveLength(1))
    expect(posted[0].body).not.toHaveProperty('presetId')
    expect(posted[0].body).not.toHaveProperty('permissionMode')
  })

  // Review Focus 4: a preset pinning a model the account cannot use is refused by
  // the create route (`ModelBlockedError` → 409), and that refusal arrives through
  // the bar's existing inline error — no second path, draft and chip kept.
  it("a preset whose model the account can't use is refused inline, like any create failure", async () => {
    const user = userEvent.setup()
    PRESETS = [preset({ model: 'fable' })]
    // Offered (gated) on this account's list, so the bar applies it explicitly.
    MODELS = [model(), model({ id: 'fable', label: 'Fable' })]
    POST_SESSIONS = async () => { throw new ApiRequestError(409, { detail: 'model blocked by policy' }) }
    renderAt('/sessions')
    await pickPreset(user, 'Bug bash')
    // The gated-tier hint the Model select already shows.
    expect(screen.getByText(/requires approval/)).toBeInTheDocument()
    await user.type(screen.getByLabelText('New session prompt'), 'go')
    await user.keyboard('{Enter}')
    await waitFor(() => expect(posted).toHaveLength(1))
    expect(posted[0].body).toMatchObject({ model: 'fable', permissionMode: 'plan' })
    expect(await screen.findByRole('alert')).toHaveTextContent('model blocked by policy')
    expect(screen.getByLabelText('New session prompt')).toHaveValue('go')
    expect(screen.getByText('Preset: Bug bash')).toBeInTheDocument()
  })

  it('renders a template through POST /templates/{id}/render and inserts the text', async () => {
    const user = userEvent.setup()
    TEMPLATES = [{
      id: 't1', name: 'Review', content: 'Review {{area}}', variables: [{ name: 'area', default: 'auth' }],
      tags: [], createdAt: null, updatedAt: null,
    }]
    const realPost = fakePost.getMockImplementation()!
    fakePost.mockImplementation(async (path: string, body?: unknown) => {
      if (path === '/templates/t1/render') { posted.push({ path, body }); return { rendered: 'Review auth' } }
      return realPost(path, body)
    })
    renderAt('/sessions')
    await user.click(await screen.findByRole('button', { name: 'Add' }))
    await user.click(screen.getByRole('menuitem', { name: /Templates/ }))
    await user.click(await screen.findByRole('menuitem', { name: /Review/ }))
    await waitFor(() => expect(screen.getByLabelText('New session prompt')).toHaveValue('Review auth'))
    expect(posted).toContainEqual({ path: '/templates/t1/render', body: { variables: { area: 'auth' } } })
    fakePost.mockImplementation(realPost)
  })
})

// ── the shared list cursor ───────────────────────────────────────────────────

describe('PromptDock — one cursor, shared with the list', () => {
  it('drives the shared highlight from the prompt (aria-activedescendant)', async () => {
    const user = userEvent.setup()
    renderAt('/sessions')
    const prompt = await screen.findByLabelText('New session prompt')

    await user.click(prompt)
    await user.keyboard('{ArrowDown}')

    // The id comes from `useSessionListState`'s nav handle — the same handle
    // `ContextList` renders its selection from. A second cursor would leave this
    // undefined no matter how the list looked.
    expect(prompt).toHaveAttribute('aria-activedescendant', 'row-a')
  })

  it('asks the shell to enter list-focus mode on Tab, and seeds the cursor', async () => {
    const user = userEvent.setup()
    const onEnterList = vi.fn()
    renderAt('/sessions', { onEnterList })
    const prompt = await screen.findByLabelText('New session prompt')

    await user.click(prompt)
    await user.tab()

    expect(onEnterList).toHaveBeenCalled()
    expect(prompt).toHaveAttribute('aria-activedescendant', 'row-a')
  })

  it('opens the highlighted session on Enter with an empty prompt', async () => {
    const user = userEvent.setup()
    renderAt('/sessions')
    const prompt = await screen.findByLabelText('New session prompt')

    await user.click(prompt)
    await user.keyboard('{ArrowDown}{ArrowDown}')
    await user.keyboard('{Enter}')

    expect(screen.getByTestId('where')).toHaveTextContent('/sessions/b|')
    expect(posted).toHaveLength(0)
  })

  // D-10: Alt+1–9 is the shell's `session.jumpN` now (it works with focus
  // anywhere, not only at this prompt), so the dock must leave it unclaimed —
  // and, mounted without the shell, it opens nothing on its own.
  it('leaves Alt+digit to the shell — the dock opens nothing by ordinal itself', async () => {
    renderAt('/sessions')
    const prompt = await screen.findByLabelText('New session prompt')
    prompt.focus()
    const ev = new KeyboardEvent('keydown', { key: '2', code: 'Digit2', altKey: true, bubbles: true, cancelable: true })
    prompt.dispatchEvent(ev)

    expect(ev.defaultPrevented).toBe(false)
    expect(screen.getByTestId('where')).toHaveTextContent('/sessions|')
  })

  it('asks the shell for help on ? with an empty prompt', async () => {
    const user = userEvent.setup()
    const onShowHelp = vi.fn()
    renderAt('/sessions', { onShowHelp })

    await user.click(await screen.findByLabelText('New session prompt'))
    await user.keyboard('?')

    expect(onShowHelp).toHaveBeenCalled()
  })
})

// ── safe-area padding ────────────────────────────────────────────────────────

describe('PromptDock — the mobile safe area', () => {
  // The dock does NOT add its own inset. `DispatchBar` and `Composer` each
  // already carry `paddingBottom: calc(env(safe-area-inset-bottom) + …)` on the
  // surface they paint, and a second one on the region would stack: ~34px of
  // inset plus 0.5rem, twice, under the input on an edge-to-edge phone.
  //
  // The dock still depends on that padding existing, so it is asserted here —
  // on the element that actually paints the bottom edge in each branch. Strip it
  // from either child and this fails, in the region that would look broken.
  /** The element that paints the dock's bottom edge — whichever branch it chose. In
   *  a session that is the prompt row BELOW the composer: an inset on the composer
   *  left the Mode/Model pickers in the home-indicator band (#1416, D3). */
  const surface = () => (dockNode() as HTMLElement).lastElementChild as HTMLElement

  it('clears the gesture bar under the DispatchBar', async () => {
    renderAt('/sessions')
    await screen.findByLabelText('New session prompt')
    expect(surface().style.paddingBottom).toContain('env(safe-area-inset-bottom)')
  })

  it('clears the gesture bar under the session composer', async () => {
    renderAt('/sessions/a')
    await screen.findByLabelText('Message')
    expect(surface().style.paddingBottom).toContain('env(safe-area-inset-bottom)')
    // …once: the composer above it adds none of its own.
    const insets = [...(dockNode() as HTMLElement).querySelectorAll<HTMLElement>('[style]')]
      .filter((el) => el.style.paddingBottom.includes('safe-area-inset-bottom'))
    expect(insets).toEqual([surface()])
  })

  it('adds no second inset of its own — the region must not double it', () => {
    renderAt('/sessions')
    expect((dockNode() as HTMLElement).style.paddingBottom).toBe('')
  })
})

// ── drafts across a session switch (a deliberate decision, not an accident) ───

describe('PromptDock — drafts across a :id change', () => {
  it('discards an unsent composer draft when the open session changes', async () => {
    // DELIBERATE, and unchanged from what ships today. `app.main` is keyed on the
    // session id so each session gets a clean reducer, which remounts the dock
    // with it; `DesktopShell` keyed the whole shell and did exactly the same.
    // Preserving drafts needs a per-session store OUTSIDE the keyed subtree —
    // out of scope here, and noted in the task report.
    const user = userEvent.setup()
    renderAt('/sessions/a')
    const first = await screen.findByLabelText('Message')
    await user.type(first, 'half-written thought')
    expect(first).toHaveValue('half-written thought')
    const before = dockNode()

    await user.click(screen.getByRole('button', { name: 'go /sessions/b' }))

    // A NEW node, not merely a present one: the keyed remount is the mechanism,
    // and `toBeInTheDocument()` would pass either way and prove nothing.
    expect(dockNode()).not.toBe(before)
    expect(await screen.findByLabelText('Message')).toHaveValue('')
  })
})
