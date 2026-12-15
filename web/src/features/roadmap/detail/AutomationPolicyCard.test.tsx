// The product Overview's Automation card: every schema field through the
// shared ConfigInput, disabled + a note until the product is live, and a
// sparse revision-checked patch on change (product automation policy phase 1).
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { ApiRequestError } from '@/api/client'
import type { Project } from '@/api/pm'
import type { ProductNode } from '@/api/roadmap'
import { AutomationPolicyCard } from './AutomationPolicyCard'

const SCHEMA = [
  { key: 'dispatch', label: 'Dispatch', type: 'enum', default: 'off', help: 'Whether the runner works this board.', choices: ['off', 'propose', 'auto'] },
  { key: 'queue_min_status', label: 'Minimum board status', type: 'enum', default: 'ready', help: '', choices: ['ready', 'triaged'] },
  { key: 'max_in_flight', label: 'Pin', type: 'int', default: 1, help: '', choices: null, surface: 'capacity' },
  { key: 'capacity_mode', label: 'Cap mode', type: 'enum', default: 'auto', help: '', choices: ['auto', 'pinned'], surface: 'capacity' },
  { key: 'ladder_top', label: 'Ladder top tier', type: 'enum', default: 'fable', help: '', choices: ['haiku', 'sonnet', 'opus', 'fable'] },
  { key: 'default_model', label: 'Session model', type: 'enum', default: 'auto', help: '', choices: ['auto', 'sonnet', 'opus'] },
  { key: 'respect_dependencies', label: 'Respect issue dependencies', type: 'bool', default: true, help: '', choices: null },
  { key: 'skip_labels', label: 'Labels to skip', type: 'string-list', default: [], help: '', choices: null },
  { key: 'risk_tolerance', label: 'Risk tolerance', type: 'enum', default: 'cautious', help: '', choices: ['cautious', 'balanced', 'bold'] },
  { key: 'session_assistance', label: 'Session assistance', type: 'enum', default: 'on', help: '', choices: ['on', 'off'] },
  { key: 'needs_you_automation', label: 'Needs-you hygiene', type: 'enum', default: 'on', help: '', choices: ['off', 'dry_run', 'on'] },
  { key: 'trusted_authors', label: 'Trusted issue authors', type: 'string-list', default: [], help: '', choices: null },
] as const

const GATES = {
  gates: [
    { id: 'artifact.merge', label: 'Merge the stage artifact PR', risk: 'low', action: 'Arm GitHub auto-merge on the PR.', reverse: 'Revert the docs commit', autoResolvesUnder: { cautious: false, balanced: true, bold: true } },
    { id: 'materialization.accept', label: 'Accept a plan decomposition', risk: 'medium', action: 'Create the epic and sub-issues.', reverse: 'Close the created issues', autoResolvesUnder: { cautious: false, balanced: false, bold: true } },
    { id: 'dispatch', label: 'Dispatch a ready issue to a coding session', risk: null, action: "Governed by the product's dispatch setting.", reverse: 'Archive the session', autoResolvesUnder: { cautious: false, balanced: false, bold: false } },
    { id: 'deploy.production', label: 'Deploy to production', risk: 'high', action: 'Never automatic.', reverse: 'Roll back', autoResolvesUnder: { cautious: false, balanced: false, bold: false } },
  ],
  tolerances: ['cautious', 'balanced', 'bold'],
  autoresolveEnabled: true,
}

// The readout row the card's read-only capacity line reads (spec 2026-09-20 D5).
const CAPACITY = {
  products: [
    { slug: 'kindash', name: 'KinDash', rank: 2, createdAt: null, dispatch: 'auto', capacityMode: 'auto', pin: 1, effectiveCap: 4, inFlight: 1, eligible: 9, constraint: null, waitingOn: null, defect: false, pipeline: 3, pipelineCap: 6, primaryRepo: 'org/kindash' },
    { slug: 'other', name: 'Other', rank: null, createdAt: null, dispatch: 'off', capacityMode: 'pinned', pin: 2, effectiveCap: 2, inFlight: 0, eligible: 0, constraint: 'dispatch_off', waitingOn: 'off', defect: false, pipeline: 0, pipelineCap: null, primaryRepo: null },
  ],
}

const h = vi.hoisted(() => ({
  implementation: { data: undefined as unknown, isPending: false, isError: false },
  coverage: { data: undefined as unknown, isPending: false, isError: false },
  schema: { data: undefined as unknown, isLoading: false, isError: false },
  gates: { data: undefined as unknown, isPending: false, isError: false },
  capacity: { data: undefined as unknown, isPending: false, isError: false },
  jobs: { data: undefined as unknown, isError: false },
  lastAction: { data: undefined as unknown },
  onboarding: { data: undefined as unknown },
  update: vi.fn(),
  updateState: { isPending: false, isError: false, error: null as unknown },
}))
vi.mock('@/api/hooks', () => ({
  usePolicySchema: () => h.schema,
  useProductImplementationPolicy: () => h.implementation,
  useProductPolicyCoverage: () => h.coverage,
  useUpdateProductPolicy: () => ({ mutate: h.update, ...h.updateState }),
  useGithubRepos: () => ({ data: [], isLoading: false }),
  useSdlcGates: () => h.gates,
  useCapacity: () => h.capacity,
  useJobs: () => h.jobs,
  useProductLastAction: () => h.lastAction,
  useOnboarding: () => h.onboarding,
}))

const JOBS = [
  { id: 'work', label: 'Keep work moving', promise: 'pick up ready issues.', rung: 'Act', engines: [] },
  { id: 'prs', label: 'Land PRs', promise: 'keep PRs green.', rung: 'Suggest', engines: [] },
  { id: 'sessions', label: 'Look after sessions', promise: 'answer routine questions.', rung: 'Act', engines: [] },
  { id: 'problems', label: 'Report problems', promise: 'file errors.', rung: 'Watch', engines: [] },
  { id: 'board', label: 'Keep the board in sync', promise: 'mirror GitHub.', rung: 'Act', engines: [
    { id: 'pm-sync', rungs: { off: 'Off', on: 'Watch' } },
    { id: 'needs-you-hygiene', rungs: { off: 'Off', dry_run: 'Watch', on: 'Act' } },
  ] },
]

const product = { slug: 'kindash', name: 'KinDash' } as ProductNode

function makeProject(over: Partial<Project> = {}): Project {
  return {
    id: 'p', slug: 'kindash', name: 'KinDash', description: null, status: null, portfolioTags: [],
    onboardingState: 'live', createdAt: null, updatedAt: null, repos: [], edges: [],
    featureCount: 0, workItemCount: 0, automationPolicy: null, automationPolicyUpdatedAt: null,
    priorityRank: null,
    ...over,
  }
}

beforeEach(() => {
  h.update.mockReset()
  h.onboarding.data = undefined
  Object.assign(h.implementation, { data: undefined, isPending: false, isError: false })
  Object.assign(h.coverage, { data: undefined, isPending: false, isError: false })
  Object.assign(h.schema, { data: SCHEMA, isLoading: false, isError: false })
  Object.assign(h.updateState, { isPending: false, isError: false, error: null })
  Object.assign(h.gates, { data: GATES, isPending: false, isError: false })
  Object.assign(h.capacity, { data: CAPACITY, isPending: false, isError: false })
  h.jobs.data = JOBS
  h.jobs.isError = false
  h.lastAction.data = undefined
})

// Every render needs Router context: the read-only capacity line links to the
// capacity page (spec 2026-09-20 D5).
function renderCard(ui: Parameters<typeof render>[0]) {
  return render(<MemoryRouter>{ui}</MemoryRouter>)
}

/** Which of the four grouped `<fieldset>`s (by its `<legend>` text) an input
 *  lives in — the DOM-level proof that grouping, not just presence, worked. */
function legendFor(input: HTMLElement): string | null {
  return input.closest('fieldset')?.querySelector('legend')?.textContent ?? null
}

describe('AutomationPolicyCard', () => {
  it('states the product\'s last action, linking to its engine events (#3766)', () => {
    h.lastAction.data = { lastAction: { text: 'o/r#7 merged', at: new Date().toISOString(), automationId: 'backlog-runner' } }
    renderCard(<AutomationPolicyCard product={product} project={makeProject()} />)
    const line = screen.getByTestId('product-last-action')
    expect(line).toHaveTextContent('last: o/r#7 merged')
    expect(line.querySelector('a')).toHaveAttribute('href', expect.stringContaining('/automations/backlog-runner?tab=events'))
  })

  it('says no actions yet when the product has none, and nothing while loading (#3766)', () => {
    renderCard(<AutomationPolicyCard product={product} project={makeProject()} />)
    expect(screen.queryByTestId('product-last-action')).toBeNull()
    h.lastAction.data = { lastAction: null }
    renderCard(<AutomationPolicyCard product={product} project={makeProject()} />)
    expect(screen.getByTestId('product-last-action')).toHaveTextContent('no actions yet')
  })

  it('renders every schema field with the default and the not-opted-in note when the policy is null', () => {
    renderCard(<AutomationPolicyCard product={product} project={makeProject({ automationPolicy: null })} />)
    expect(screen.getByText(/Keep work moving is Off until you choose a level for it/)).toBeInTheDocument()
    expect(screen.getByLabelText('Keep work moving')).toHaveValue('off')
    expect(screen.getByLabelText('Ladder top tier')).toHaveValue('fable')
    expect(screen.getByLabelText('Session model')).toHaveValue('auto')
    expect(screen.getByLabelText('Respect issue dependencies')).toBeChecked()
  })

  it('saves trusted authors while the product is still onboarding (#3449)', () => {
    renderCard(<AutomationPolicyCard product={product} project={makeProject({
      onboardingState: 'registered', automationPolicy: null })} />)
    const input = screen.getByLabelText('Trusted issue authors')
    fireEvent.change(input, { target: { value: 'steiner385' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(h.update).toHaveBeenCalledWith({
      policy: { trusted_authors: ['steiner385'] }, expectedUpdatedAt: null,
    })
  })

  it('keeps the not-opted-in note for a product seeded with trusted authors only (#3449)', () => {
    renderCard(<AutomationPolicyCard product={product} project={makeProject({
      automationPolicy: { trusted_authors: ['app/viberpit'] },
    })} />)
    expect(screen.getByText(/Keep work moving is Off until you choose a level for it/)).toBeInTheDocument()
  })

  it('adding a skip label sends the full list, additive to whatever is already there', () => {
    renderCard(<AutomationPolicyCard product={product} project={makeProject({
      automationPolicy: { skip_labels: ['renovate'] },
    })} />)
    const input = screen.getByLabelText('Labels to skip')
    fireEvent.change(input, { target: { value: 'on-hold' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(h.update).toHaveBeenCalledWith({
      policy: { skip_labels: ['renovate', 'on-hold'] }, expectedUpdatedAt: null,
    })
  })

  it('a change sends only the edited key and the observed revision', () => {
    renderCard(<AutomationPolicyCard product={product} project={makeProject({ automationPolicy: null })} />)
    fireEvent.change(screen.getByLabelText('Keep work moving'), { target: { value: 'auto' } })
    expect(h.update).toHaveBeenCalledWith({ policy: { dispatch: 'auto' }, expectedUpdatedAt: null })
  })

  it('reads existing policy values over the defaults', () => {
    renderCard(<AutomationPolicyCard product={product} project={makeProject({
      automationPolicy: { dispatch: 'propose', queue_min_status: 'triaged' },
    })} />)
    expect(screen.queryByText(/Keep work moving is Off until you choose a level for it/)).toBeNull()
    expect(screen.getByLabelText('Keep work moving')).toHaveValue('propose')
    expect(screen.getByLabelText('Minimum board status')).toHaveValue('triaged')
  })

  it('a failed schema fetch banners instead of skeletoning forever', () => {
    Object.assign(h.schema, { data: undefined, isLoading: false, isError: true })
    renderCard(<AutomationPolicyCard product={product} project={makeProject()} />)
    expect(screen.getByText('Could not load the automation settings.')).toBeInTheDocument()
    expect(screen.queryByLabelText('Keep work moving')).toBeNull()
  })

  it('a rejected save is bannered rather than springing the control back silently', () => {
    Object.assign(h.updateState, {
      isError: true,
      error: new ApiRequestError(422, { detail: { message: 'max_in_flight must be an int' } }),
    })
    renderCard(<AutomationPolicyCard product={product} project={makeProject()} />)
    expect(screen.getByText('max_in_flight must be an int')).toBeInTheDocument()
    // …and the fields stay on screen so the value can be corrected in place.
    expect(screen.getByLabelText('Keep work moving')).toBeInTheDocument()
  })

  it('disables every field but Trust and shows the not-live note until the product is live', () => {
    renderCard(<AutomationPolicyCard product={product} project={makeProject({ onboardingState: 'map_merged' })} />)
    expect(screen.getByText('Available once KinDash is live.')).toBeInTheDocument()
    expect(screen.getByText(/Trusted authors can be edited now/)).toBeInTheDocument()
    expect(screen.getByLabelText('Trusted issue authors')).toBeEnabled()
    expect(screen.getByLabelText('Keep work moving')).toBeDisabled()
    expect(screen.getByLabelText('Minimum board status')).toBeDisabled()
    expect(screen.getByLabelText('Respect issue dependencies')).toBeDisabled()
    expect(screen.getByRole('link', { name: 'Adjust on Delivery → Capacity' })).toBeInTheDocument()
  })

  // #3797: the lock has to say why and what to do next, and link there.
  it('names the next onboarding step in the lock and links to the onboarding steps', () => {
    h.onboarding.data = { state: 'registered', action: { type: 'propose_map' } }
    renderCard(<AutomationPolicyCard product={product} project={makeProject({ onboardingState: 'registered' })} />)
    expect(screen.getByText('Available once KinDash is live — next step: Propose capability map.')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Go to onboarding →' }))
      .toHaveAttribute('href', '/roadmap/kindash?tab=overview#onboarding')
  })

  it('shows no lock once the product is live', () => {
    renderCard(<AutomationPolicyCard product={product} project={makeProject()} />)
    expect(screen.queryByText(/Available once KinDash is live/)).toBeNull()
    expect(screen.queryByRole('link', { name: 'Go to onboarding →' })).toBeNull()
  })

  it('opens Advanced before the product is live, the only way to reach Trust during onboarding', () => {
    const { container } = renderCard(<AutomationPolicyCard product={product} project={makeProject({ onboardingState: 'map_merged' })} />)
    const advanced = container.querySelector('details') as HTMLDetailsElement
    expect(advanced.open).toBe(true)
    expect(advanced.contains(screen.getByLabelText('Trusted issue authors'))).toBe(true)
  })

  it('lists every gate with its verdict under the configured tolerance', () => {
    renderCard(<AutomationPolicyCard product={product} project={makeProject({ automationPolicy: { risk_tolerance: 'balanced' } })} />)
    expect(screen.getByRole('heading', { name: 'Gates under balanced' })).toBeInTheDocument()
    const rows = screen.getAllByRole('row').slice(1)
    expect(rows).toHaveLength(4)
    expect(rows[0]).toHaveTextContent('Merge the stage artifact PR')
    expect(rows[0]).toHaveTextContent('Arm GitHub auto-merge on the PR.')
    expect(rows[0]).toHaveTextContent('Automatic')
    expect(rows[1]).toHaveTextContent('Waits for you')
    expect(rows[2]).toHaveTextContent('Policy-owned')
    expect(rows[3]).toHaveTextContent('Waits for you')
    // A policy-owned gate carries no risk level; the cell says which, never a
    // bare em dash (the house rule against em dashes in shipped copy).
    expect(rows[2]).toHaveTextContent('policy')
    for (const row of rows) expect(row).not.toHaveTextContent('—')
    expect(screen.queryByText(/switched off/)).not.toBeInTheDocument()
  })

  it('defaults to cautious and marks nothing automatic', () => {
    renderCard(<AutomationPolicyCard product={product} project={makeProject({ automationPolicy: null })} />)
    expect(screen.getByRole('heading', { name: 'Gates under cautious' })).toBeInTheDocument()
    expect(screen.queryByText('Automatic')).not.toBeInTheDocument()
  })

  it('says every gate waits when the kill switch is off, whatever the tolerance', () => {
    Object.assign(h.gates, { data: { ...GATES, autoresolveEnabled: false } })
    renderCard(<AutomationPolicyCard product={product} project={makeProject({ automationPolicy: { risk_tolerance: 'bold' } })} />)
    expect(screen.getByText(/Auto-resolve is switched off for this deployment/)).toBeInTheDocument()
    expect(screen.queryByText('Automatic')).not.toBeInTheDocument()
  })

  it('reports a gate list that will not load', () => {
    Object.assign(h.gates, { data: undefined, isPending: false, isError: true })
    renderCard(<AutomationPolicyCard product={product} project={makeProject()} />)
    expect(screen.getByText('Gate list is unavailable.')).toBeInTheDocument()
  })

  // Findability (spec D9): the flat field list used to bury the capacity
  // dials among model and gate settings with no way back to the real capacity
  // page. Grouping is verified at the DOM level (which fieldset's legend an
  // input sits under), not just "the legend text exists somewhere".
  it('groups the remaining fields into Trust / Queue fieldsets inside one collapsed Advanced', () => {
    const { container } = renderCard(<AutomationPolicyCard product={product} project={makeProject({ automationPolicy: null })} />)
    const legends = Array.from(container.querySelectorAll('legend')).map((el) => el.textContent)
    expect(legends).toEqual(['Jobs', 'Trust', 'Queue', 'Models'])
    const advanced = container.querySelector('details') as HTMLDetailsElement
    expect(advanced.open).toBe(false)
    expect(advanced.querySelector('summary')).toHaveTextContent('Advanced')
    expect(Array.from(advanced.querySelectorAll('legend')).map((el) => el.textContent)).toEqual(['Trust', 'Queue', 'Models'])
    expect(legendFor(screen.getByLabelText('Trusted issue authors'))).toBe('Trust')
    expect(legendFor(screen.getByLabelText('Minimum board status'))).toBe('Queue')
    expect(legendFor(screen.getByLabelText('Respect issue dependencies'))).toBe('Queue')
    expect(legendFor(screen.getByLabelText('Labels to skip'))).toBe('Queue')
    expect(legendFor(screen.getByLabelText('Ladder top tier'))).toBe('Models')
  })

  it('leads with a Jobs section holding exactly the four caps, in order', () => {
    const { container } = renderCard(<AutomationPolicyCard product={product} project={makeProject({ automationPolicy: null })} />)
    const jobs = screen.getByLabelText('Keep work moving').closest('fieldset') as HTMLElement
    expect(container.querySelector('fieldset')).toBe(jobs)
    expect(jobs.querySelector('legend')).toHaveTextContent('Jobs')
    const labels = Array.from(jobs.querySelectorAll('label')).map((l) => l.textContent)
    expect(labels).toEqual(['Keep work moving', 'Look after sessions', 'Keep the board in sync', 'How much may run without you'])
    expect(container.querySelector('details')?.contains(jobs)).toBe(false)
  })

  it('says what the selected word does, per cap, at body contrast', () => {
    renderCard(<AutomationPolicyCard product={product} project={makeProject({ automationPolicy: { dispatch: 'propose', session_assistance: 'off', needs_you_automation: 'dry_run' } })} />)
    expect(screen.getByText('Ready issues are proposed; you start them.')).toHaveClass('text-ink')
    expect(screen.getByText('Sessions for this product get no automatic answers or nudges.')).toBeInTheDocument()
    expect(screen.getByText('Stale cards are noted for you; nothing is moved.')).toBeInTheDocument()
    expect(screen.queryByText(/Fleet job:/)).toBeNull()
  })

  it('covers the remaining words', () => {
    renderCard(<AutomationPolicyCard product={product} project={makeProject({ automationPolicy: { dispatch: 'auto', session_assistance: 'on', needs_you_automation: 'on' } })} />)
    expect(screen.getByText('Ready issues are picked up and worked automatically.')).toBeInTheDocument()
    expect(screen.getByText("Sessions get the same help as the fleet's Look after sessions job.")).toBeInTheDocument()
    expect(screen.getByText("Stale cards are tidied within this product's risk setting.")).toBeInTheDocument()
  })

  it('describes Off for dispatch and the board', () => {
    renderCard(<AutomationPolicyCard product={product} project={makeProject({ automationPolicy: { dispatch: 'off', needs_you_automation: 'off' } })} />)
    expect(screen.getByText('No new issues are picked up for this product.')).toBeInTheDocument()
    expect(screen.getByText('Board cards are left as they are.')).toBeInTheDocument()
  })

  it('falls back to the fleet job promise for a word it has no consequence for', () => {
    renderCard(<AutomationPolicyCard product={product} project={makeProject({ automationPolicy: { dispatch: 'mystery' } })} />)
    expect(screen.getByText('Fleet job: pick up ready issues.')).toBeInTheDocument()
  })

  it('keeps Issue implementation eligibility and Repository coverage inside Advanced', () => {
    const { container } = renderCard(<AutomationPolicyCard product={product} project={makeProject()} />)
    const advanced = container.querySelector('details') as HTMLElement
    for (const name of ['Issue implementation eligibility', 'Repository coverage']) {
      expect(advanced.contains(screen.getByRole('heading', { name }))).toBe(true)
    }
  })

  it('shows ladder words and saves the stored values only', () => {
    renderCard(<AutomationPolicyCard product={product} project={makeProject({ automationPolicy: { dispatch: 'propose', needs_you_automation: 'dry_run' } })} />)
    const optionTexts = (label: string) => Array.from((screen.getByLabelText(label) as HTMLSelectElement).options).map((o) => o.textContent)
    expect(optionTexts('Keep work moving')).toEqual(['Off', 'Suggest', 'Act'])
    expect(optionTexts('Look after sessions')).toEqual(['Off', 'Follow fleet'])
    expect(optionTexts('Keep the board in sync')).toEqual(['Off', 'Watch', 'Act'])
    expect(screen.getByLabelText('Keep work moving')).toHaveValue('propose')
    expect(screen.getByLabelText('Keep the board in sync')).toHaveValue('dry_run')
    fireEvent.change(screen.getByLabelText('Keep the board in sync'), { target: { value: 'on' } })
    expect(h.update).toHaveBeenLastCalledWith({ policy: { needs_you_automation: 'on' }, expectedUpdatedAt: null })
    fireEvent.change(screen.getByLabelText('Look after sessions'), { target: { value: 'off' } })
    expect(h.update).toHaveBeenLastCalledWith({ policy: { session_assistance: 'off' }, expectedUpdatedAt: null })
    fireEvent.change(screen.getByLabelText('How much may run without you'), { target: { value: 'bold' } })
    expect(h.update).toHaveBeenLastCalledWith({ policy: { risk_tolerance: 'bold' }, expectedUpdatedAt: null })
  })

  it('does not guess the board ladder before the jobs load', () => {
    h.jobs.data = undefined
    renderCard(<AutomationPolicyCard product={product} project={makeProject()} />)
    expect(screen.getByLabelText('Keep the board in sync')).toBeDisabled()
    expect(screen.getByLabelText('Keep work moving')).toBeEnabled()
  })

  it('keeps the board cap editable over the raw choices, with a note, when the jobs fetch fails', () => {
    h.jobs.data = undefined
    h.jobs.isError = true
    renderCard(<AutomationPolicyCard product={product} project={makeProject({ automationPolicy: { needs_you_automation: 'dry_run' } })} />)
    const select = screen.getByLabelText('Keep the board in sync') as HTMLSelectElement
    expect(select).toBeEnabled()
    expect(Array.from(select.options).map((o) => o.value)).toEqual(['off', 'dry_run', 'on'])
    expect(select).toHaveValue('dry_run')
    expect(screen.getByText(/Could not load the job levels/)).toBeInTheDocument()
    fireEvent.change(select, { target: { value: 'on' } })
    expect(h.update).toHaveBeenLastCalledWith({ policy: { needs_you_automation: 'on' }, expectedUpdatedAt: null })
  })

  it('shows Land PRs and Report problems read-only at the fleet rung, linking to Delivery', () => {
    renderCard(<AutomationPolicyCard product={product} project={makeProject()} />)
    const list = screen.getByRole('list', { name: 'Fleet jobs' })
    const items = Array.from(list.querySelectorAll('li'))
    expect(items[0]).toHaveTextContent('Land PRs')
    expect(items[0]).toHaveTextContent('Suggest')
    expect(items[1]).toHaveTextContent('Report problems')
    expect(items[1]).toHaveTextContent('Watch')
    expect(list.querySelector('select, input')).toBeNull()
    const links = screen.getAllByRole('link', { name: 'See on Delivery' })
    expect(links.map((l) => l.getAttribute('href'))).toEqual(['/delivery?job=prs', '/delivery?job=problems'])
  })

  it('renders no field key twice', () => {
    const { container } = renderCard(<AutomationPolicyCard product={product} project={makeProject()} />)
    const ids = Array.from(container.querySelectorAll('[id]')).map((el) => el.id)
    expect(new Set(ids).size).toBe(ids.length)
    for (const key of ['dispatch', 'session_assistance', 'needs_you_automation', 'risk_tolerance']) {
      expect(container.querySelectorAll(`#${key}`)).toHaveLength(1)
    }
  })

  it('renders no control for a Capacity-owned field (spec 2026-09-20 D5)', () => {
    renderCard(<AutomationPolicyCard product={product} project={makeProject({ automationPolicy: { max_in_flight: 3 } })} />)
    expect(screen.queryByLabelText('Pin')).toBeNull()
    expect(screen.queryByLabelText('Cap mode')).toBeNull()
    expect(screen.queryByText('Pin')).toBeNull()
    expect(screen.queryByText('Cap mode')).toBeNull()
    // …and the line reads the READOUT (effective cap 4), not the stored pin (3).
    expect(screen.getByText('Capacity: rank 2 · auto (effective cap 4) · 1 in flight · pipeline 3/6.')).toBeInTheDocument()
  })

  it('a pinned product says pin, an unranked one says unranked', () => {
    renderCard(<AutomationPolicyCard product={{ slug: 'other', name: 'Other' } as ProductNode} project={makeProject({ slug: 'other' })} />)
    expect(screen.getByText('Capacity: unranked · pinned (pin 2) · 0 in flight · pipeline 0/∞.')).toBeInTheDocument()
  })

  it('without a readout row the line still links to the capacity page', () => {
    Object.assign(h.capacity, { data: undefined })
    renderCard(<AutomationPolicyCard product={product} project={makeProject()} />)
    expect(screen.getByText('Capacity: rank, cap mode, pin and pipeline cap are set on Delivery → Capacity.')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Adjust on Delivery → Capacity' })).toHaveAttribute('href', '/delivery?scope=capacity')
  })

  it('the read-only capacity line links to the capacity page and is never disabled', () => {
    renderCard(<AutomationPolicyCard product={product} project={makeProject()} />)
    expect(screen.getByText('Capacity: rank 2 · auto (effective cap 4) · 1 in flight · pipeline 3/6.')).toBeInTheDocument()
    const link = screen.getByRole('link', { name: 'Adjust on Delivery → Capacity' })
    expect(link).toHaveAttribute('href', '/delivery?scope=capacity')
    expect(link.closest('fieldset')).toBeNull()
    expect(screen.queryByRole('link', { name: "See the fleet's capacity" })).toBeNull()
  })

  it('places a field the grouping lists do not recognize into Queue rather than dropping it', () => {
    Object.assign(h.schema, { data: [
      ...SCHEMA,
      { key: 'not_yet_categorized', label: 'Not yet categorized', type: 'bool', default: false, help: '', choices: null },
    ] })
    renderCard(<AutomationPolicyCard product={product} project={makeProject()} />)
    expect(legendFor(screen.getByLabelText('Not yet categorized'))).toBe('Queue')
  })

  it('groups the triage dials (#2908) under Gates, with the server schema defaults', () => {
    Object.assign(h.schema, { data: [
      ...SCHEMA,
      { key: 'triage_auto_accept_repeat', label: 'Auto-accept after repeats', type: 'int', default: 3, help: '0 = off', choices: null },
      { key: 'triage_dismiss_bot_artifacts', label: 'Dismiss bot artifacts', type: 'bool', default: true, help: '', choices: null },
      { key: 'triage_bot_artifact_patterns', label: 'Bot artifact patterns', type: 'string-list', default: [], help: '', choices: null },
    ] })
    renderCard(<AutomationPolicyCard product={product} project={makeProject()} />)
    const repeat = screen.getByLabelText('Auto-accept after repeats')
    expect(legendFor(repeat)).toBe('Gates')
    expect(repeat).toHaveValue(3)
    const dismissBots = screen.getByLabelText('Dismiss bot artifacts')
    expect(legendFor(dismissBots)).toBe('Gates')
    expect(dismissBots).toBeChecked()
    expect(legendFor(screen.getByLabelText('Bot artifact patterns'))).toBe('Gates')
  })

})


describe('repository coverage', () => {
  it('renders server evidence and product links without treating coverage as permission', () => {
    h.coverage.data = {
      projectSlug: 'kindash', observedAt: '2026-09-14T12:00:00Z', scope: 'repository-coverage',
      explanation: 'Registration diagnostics only; this does not authorize automation.',
      repositories: [
        { requestedRepo: 'org/old', canonicalRepo: 'org/current', state: 'unique',
          owner: { id: 'p', slug: 'kindash' }, candidates: [{ id: 'p', slug: 'kindash' }],
          unresolvedRepos: [], reason: 'One registered product owns this repository.' },
        { requestedRepo: 'org/shared', canonicalRepo: 'org/shared', state: 'ambiguous',
          owner: null, candidates: [{ id: 'q', slug: 'other product' }],
          unresolvedRepos: [], reason: 'Multiple products register the same repository.' },
        { requestedRepo: 'org/unknown', canonicalRepo: null, state: 'unresolved',
          owner: null, candidates: [], unresolvedRepos: ['org/private'],
          reason: 'Could not verify a registered repository.' },
        { requestedRepo: 'org/missing', canonicalRepo: 'org/missing', state: 'missing',
          owner: null, candidates: [], unresolvedRepos: [], reason: 'No registered product.' },
      ],
    }
    renderCard(<AutomationPolicyCard product={product} project={makeProject()} />)
    expect(screen.getByText('Registration diagnostics only; this does not authorize automation.')).toBeInTheDocument()
    expect(screen.getByText('One registered product owns this repository.')).toBeInTheDocument()
    expect(screen.getByText('Multiple products register the same repository.')).toBeInTheDocument()
    expect(screen.getByText('Could not verify a registered repository.')).toBeInTheDocument()
    expect(screen.getByText('No registered product.')).toBeInTheDocument()
    expect(screen.getByText(/org\/private/)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'other product' })).toHaveAttribute('href', '/roadmap/other%20product')
    expect(screen.getByRole('link', { name: 'kindash' })).toHaveAttribute('href', '/roadmap/kindash')
    expect(h.update).not.toHaveBeenCalled()
  })

  it.each([true, false])('keeps policy controls when coverage is unavailable (error %s)', (isError) => {
    Object.assign(h.coverage, { isError })
    renderCard(<AutomationPolicyCard product={product} project={makeProject()} />)
    expect(screen.getByText('Repository coverage is unavailable.')).toBeInTheDocument()
    expect(screen.getByLabelText('Keep work moving')).toBeEnabled()
  })

  it('identifies loading and empty registration states', () => {
    Object.assign(h.coverage, { isPending: true })
    const view = renderCard(<AutomationPolicyCard product={product} project={makeProject()} />)
    expect(screen.getByText('Checking repository coverage…')).toBeInTheDocument()
    Object.assign(h.coverage, { isPending: false, data: {
      projectSlug: 'kindash', observedAt: '2026-09-14T12:00:00Z', scope: 'repository-coverage',
      explanation: 'Registration diagnostics only.', repositories: [],
    } })
    view.rerender(<MemoryRouter><AutomationPolicyCard product={product} project={makeProject()} /></MemoryRouter>)
    expect(screen.getByText('No repositories are registered for this product.')).toBeInTheDocument()
  })
})

describe('implementation eligibility', () => {
  function policyPreview() {
    const permitted = {
      state: 'permitted', configuredDispatch: 'propose', policySource: 'product_policy',
      productId: 'p', productSlug: 'kindash', canonicalRepo: 'org/repo', approvalRequired: false,
      observedAt: '2026-09-15T12:00:00Z', policyRevision: 'revision',
      remainingChecks: ['target_ownership', 'engine'], note: 'Target checks still apply; this preview is not an authorization token.',
      constraints: [{ code: 'capacity_available', state: 'permitted', text: 'Successful capacity detail.', link: null }],
    }
    return {
      projectSlug: 'kindash', observedAt: '2026-09-15T12:00:00Z',
      scope: 'implementation-policy-eligibility', explanation: 'Implementation policy eligibility only.',
      repositories: [{
        requestedRepo: 'org/repo', canonicalRepo: 'org/repo', coverageState: 'unique', decisions: {
          automaticImplementation: {
            ...permitted, state: 'refused', approvalRequired: true,
            constraints: [{ code: 'approval_required', state: 'refused', text: 'The product requires approval.', link: '/roadmap/kindash' }],
          },
          automaticProposal: permitted,
          manualImplementation: { ...permitted, state: 'unknown', constraints: [
            { code: 'capacity_unknown', state: 'unknown', text: 'Capacity could not be established.', link: null },
          ] },
        },
      }],
    }
  }

  it('renders server eligibility and blocking reasons without inferring permission from settings', () => {
    h.implementation.data = policyPreview()
    renderCard(<AutomationPolicyCard product={product} project={makeProject({ automationPolicy: { dispatch: 'auto' } })} />)
    expect(screen.getByText('Automatic implementation: refused')).toBeInTheDocument()
    expect(screen.getByText('Automatic proposals: permitted')).toBeInTheDocument()
    expect(screen.getByText('Manual implementation: unknown')).toBeInTheDocument()
    expect(screen.getByText('Approval required before implementation.')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'The product requires approval.' })).toHaveAttribute('href', '/roadmap/kindash')
    expect(screen.getByText('Capacity could not be established.')).toBeInTheDocument()
    expect(screen.queryByText('Successful capacity detail.')).not.toBeInTheDocument()
    expect(screen.getAllByText('Target checks still apply; this preview is not an authorization token.')).toHaveLength(1)
    expect(screen.getByText(/Manual implementation is a one-time request/)).toBeInTheDocument()
    expect(h.update).not.toHaveBeenCalled()
  })

  it.each([true, false])('keeps settings available when implementation policy is unavailable (error %s)', (isError) => {
    Object.assign(h.implementation, { isError })
    renderCard(<AutomationPolicyCard product={product} project={makeProject()} />)
    expect(screen.getByText('Implementation policy is unavailable.')).toBeInTheDocument()
    expect(screen.getByLabelText('Keep work moving')).toBeEnabled()
    expect(screen.getByText('Repository coverage is unavailable.')).toBeInTheDocument()
  })

  it('shows pending and empty decisions explicitly', () => {
    h.implementation.isPending = true
    const view = renderCard(<AutomationPolicyCard product={product} project={makeProject()} />)
    expect(screen.getByText('Checking implementation policy…')).toBeInTheDocument()
    Object.assign(h.implementation, { isPending: false, data: { ...policyPreview(), repositories: [] } })
    view.rerender(<MemoryRouter><AutomationPolicyCard product={product} project={makeProject()} /></MemoryRouter>)
    expect(screen.getByText('No repository implementation decisions are available.')).toBeInTheDocument()
  })
})


it('disables all settings while a save is pending', () => {
  h.updateState.isPending = true
  renderCard(<AutomationPolicyCard product={product} project={makeProject()} />)
  expect(screen.getByLabelText('Keep work moving')).toBeDisabled()
  expect(screen.getByLabelText('Minimum board status')).toBeDisabled()
  expect(screen.getByLabelText('Respect issue dependencies')).toBeDisabled()
})

it('preserves the exact revision without rounding microseconds', () => {
  const revision = '2026-09-17T01:00:00.123456+00:00'
  renderCard(<AutomationPolicyCard product={product} project={makeProject({ automationPolicyUpdatedAt: revision })} />)
  fireEvent.change(screen.getByLabelText('Keep work moving'), { target: { value: 'auto' } })
  expect(h.update).toHaveBeenCalledWith({ policy: { dispatch: 'auto' }, expectedUpdatedAt: revision })
})
