import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { MemoryRouter } from 'react-router-dom'

import { ApiRequestError } from '@/api/client'

import { OnboardingWizard } from '../OnboardingWizard'

const classify = vi.fn().mockResolvedValue({ dispatched: 3 })
const proposeMap = vi.fn().mockResolvedValue({ sessionId: null })
const proposeConstitution = vi.fn().mockResolvedValue({ sessionId: null })
const fetchOnboarding = vi.fn()
const advanceMap = vi.fn().mockResolvedValue({ onboardingState: 'map_merged' })
const advanceLive = vi.fn().mockResolvedValue({ onboardingState: 'live' })
// Unanswered unless a test answers them: the wizard's other steps never read them.
const fetchProject = vi.fn<(...a: unknown[]) => Promise<unknown>>(() => new Promise(() => {}))
const fetchAutomations = vi.fn<(...a: unknown[]) => Promise<unknown>>(() => new Promise(() => {}))

vi.mock('@/api/pm', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/pm')>()),
  fetchOnboarding: (...a: unknown[]) => fetchOnboarding(...a),
  runClassify: (...a: unknown[]) => classify(...a),
  proposeMap: (...a: unknown[]) => proposeMap(...a),
  proposeConstitution: (...a: unknown[]) => proposeConstitution(...a),
  advanceMap: (...a: unknown[]) => advanceMap(...a),
  advanceLive: (...a: unknown[]) => advanceLive(...a),
}))

vi.mock('@/api/automations', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/automations')>()),
  fetchAutomations: (...a: unknown[]) => fetchAutomations(...a),
}))

vi.mock('@/api/roadmap', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/roadmap')>()),
  fetchProject: (...a: unknown[]) => fetchProject(...a),
}))

const BASE_COUNTS = {
  repoCount: 1, backfillDoneCount: 1, featureCount: 4,
  openUnclassifiedCount: 30, pendingProposalCount: 0,
}

const MAP_PR = {
  branch: 'pm/feature-map-viberpit',
  url: 'https://github.com/o/r/pulls?q=is%3Apr+head%3Apm%2Ffeature-map-viberpit',
}

function renderWizard() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter><OnboardingWizard slug="viberpit" /></MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('OnboardingWizard', () => {
  it('offers the Classify action for a map_merged project', async () => {
    fetchOnboarding.mockResolvedValueOnce({
      state: 'map_merged', action: { type: 'classify' },
      counts: BASE_COUNTS,
      mapPr: null,
    })
    renderWizard()
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /classify backlog/i }))
        .toBeInTheDocument())
    expect(screen.getByText(/30 open items/i)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /classify backlog/i }))
    await waitFor(() => expect(classify).toHaveBeenCalledWith('viberpit'))
  })

  it('offers the Propose capability map button for a propose_map action', async () => {
    fetchOnboarding.mockResolvedValueOnce({
      state: 'registered', action: { type: 'propose_map' },
      counts: BASE_COUNTS,
      mapPr: null,
    })
    renderWizard()
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /next: propose feature map/i }))
        .toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: /next: propose feature map/i }))
    await waitFor(() => expect(proposeMap).toHaveBeenCalledWith('viberpit'))
  })

  it('lists the onboarding steps with the current one highlighted (#3797)', async () => {
    fetchOnboarding.mockResolvedValueOnce({
      state: 'registered', action: { type: 'propose_map' },
      counts: BASE_COUNTS,
      mapPr: null,
    })
    renderWizard()
    const list = await screen.findByRole('list', { name: /onboarding steps/i })
    expect(list.querySelectorAll('li')).toHaveLength(6)
    const current = list.querySelector('[aria-current="step"]')
    expect(current?.textContent).toMatch(/Propose feature map/)
  })

  it('renders the server error inline under Propose capability map when it fails', async () => {
    fetchOnboarding.mockResolvedValueOnce({
      state: 'registered', action: { type: 'propose_map' },
      counts: BASE_COUNTS,
      mapPr: null,
    })
    proposeMap.mockRejectedValueOnce(
      new ApiRequestError(409, { detail: { message: 'nope' } }))
    renderWizard()
    fireEvent.click(await screen.findByRole('button', { name: /next: propose feature map/i }))
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('nope')
    expect(alert).toHaveClass('text-danger')
  })

  it('renders the server error inline under Classify backlog when it fails', async () => {
    fetchOnboarding.mockResolvedValueOnce({
      state: 'map_merged', action: { type: 'classify' },
      counts: BASE_COUNTS,
      mapPr: null,
    })
    classify.mockRejectedValueOnce(
      new ApiRequestError(409, { detail: { message: 'nope' } }))
    renderWizard()
    fireEvent.click(await screen.findByRole('button', { name: /classify backlog/i }))
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('nope')
    expect(alert).toHaveClass('text-danger')
  })

  it('await_map_pr: links to the PR search, offers Map merged and Propose again', async () => {
    fetchOnboarding.mockResolvedValueOnce({
      state: 'map_proposed', action: { type: 'await_map_pr' },
      counts: BASE_COUNTS, mapPr: MAP_PR,
    })
    renderWizard()
    const link = await screen.findByRole('link', { name: /open the capability-map pr/i })
    expect(link).toHaveAttribute('href', MAP_PR.url)
    fireEvent.click(screen.getByRole('button', { name: /map merged/i }))
    await waitFor(() => expect(advanceMap).toHaveBeenCalledWith('viberpit'))
    fireEvent.click(screen.getByRole('button', { name: /propose again/i }))
    await waitFor(() => expect(proposeMap).toHaveBeenCalledWith('viberpit'))
  })

  it('await_map_pr without a primary repo still offers the advance, without a link', async () => {
    fetchOnboarding.mockResolvedValueOnce({
      state: 'map_proposed', action: { type: 'await_map_pr' },
      counts: BASE_COUNTS, mapPr: null,
    })
    renderWizard()
    await screen.findByRole('button', { name: /map merged/i })
    expect(screen.queryByRole('link')).toBeNull()
  })

  it('await_triage: links to the inbox scoped to this product and offers Go live', async () => {
    fetchOnboarding.mockResolvedValueOnce({
      state: 'classifying', action: { type: 'await_triage' },
      counts: { ...BASE_COUNTS, pendingProposalCount: 4 }, mapPr: MAP_PR,
    })
    renderWizard()
    const link = await screen.findByRole('link', { name: /review 4 proposals in the inbox/i })
    expect(link).toHaveAttribute('href', '/roadmap?scope=inbox&product=viberpit')
    fireEvent.click(screen.getByRole('button', { name: /go live/i }))
    await waitFor(() => expect(advanceLive).toHaveBeenCalledWith('viberpit'))
  })

  // The final step states the newly-live dispatch default (automation-jobs spec §7)
  // — only when it will come true: no stored dispatch AND the Backlog Runner on.
  const PICKUP = 'This product will start picking up Ready issues.'
  const CHANGE = "You can change this on the product's Automation card once it's live."
  // The server's published `paused` (disabled or mode off), never re-derived here.
  const RUNNER_ON = [{ id: 'backlog-runner', enabled: true, mode: null, paused: false }]
  const awaitTriage = () => fetchOnboarding.mockResolvedValueOnce({
    state: 'classifying', action: { type: 'await_triage' },
    counts: BASE_COUNTS, mapPr: null,
  })
  const pickupLine = () => screen.queryByText((_, el) => el?.tagName === 'P' && el.textContent?.includes(PICKUP) === true)

  it('await_triage: says the product will start picking up Ready issues and where to change it once live', async () => {
    awaitTriage()
    fetchProject.mockResolvedValueOnce({ slug: 'viberpit', automationPolicy: { trusted_authors: [] } })
    fetchAutomations.mockResolvedValueOnce(RUNNER_ON)
    renderWizard()
    const line = await screen.findByText((_, el) => el?.tagName === 'P' && el.textContent?.includes(PICKUP) === true)
    expect(line.textContent?.replace(/\s+/g, ' ')).toBe(`${PICKUP} ${CHANGE}`)
    // No link: pre-live, the Automation card's controls are locked.
    expect(within(line).queryByRole('link')).toBeNull()
  })

  it.each([
    ['dispatch is stored, even Off', { dispatch: 'off' }, RUNNER_ON],
    ['the Backlog Runner is paused', {}, [{ id: 'backlog-runner', enabled: false, mode: 'on', paused: true }]],
    ['the Backlog Runner pause state is unknown', {}, [{ id: 'backlog-runner', enabled: true, mode: 'on' }]],
    ['the Backlog Runner is missing', {}, []],
    ['the project has not loaded', undefined, RUNNER_ON],
  ])('await_triage: no pickup line when %s', async (_, policy, automations) => {
    awaitTriage()
    if (policy) fetchProject.mockResolvedValueOnce({ slug: 'viberpit', automationPolicy: policy })
    fetchAutomations.mockResolvedValueOnce(automations)
    renderWizard()
    await screen.findByRole('button', { name: /go live/i })
    await waitFor(() => expect(fetchAutomations).toHaveBeenCalled())
    await waitFor(() => expect(fetchProject).toHaveBeenCalled())
    // Let both answers land before asserting the absence.
    await new Promise((r) => setTimeout(r, 0))
    expect(pickupLine()).toBeNull()
  })

  it('register: says plainly that no repository is attached', async () => {
    fetchOnboarding.mockResolvedValueOnce({
      state: 'registered', action: { type: 'register' },
      counts: { ...BASE_COUNTS, repoCount: 0 }, mapPr: null,
    })
    renderWizard()
    await screen.findByText(/no repository is attached to this product/i)
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('renders the reason text for a needs_human action', async () => {
    fetchOnboarding.mockResolvedValueOnce({
      state: 'registered',
      action: { type: 'needs_human', reason: 'GitHub App not installed' },
      counts: BASE_COUNTS,
      mapPr: null,
    })
    renderWizard()
    await waitFor(() =>
      expect(screen.getByText(/needs attention.*GitHub App not installed/i))
        .toBeInTheDocument())
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('renders nothing when state is live and no constitution is offered', async () => {
    fetchOnboarding.mockResolvedValueOnce({
      state: 'live', action: { type: 'live' },
      counts: BASE_COUNTS,
      mapPr: null,
      offerConstitution: false,
    })
    const { container } = renderWizard()
    // Give the query time to resolve, then assert the wizard is absent
    await waitFor(() => expect(fetchOnboarding).toHaveBeenCalled())
    // The live guard returns null — no wizard content should exist
    expect(container.firstChild).toBeNull()
  })

  it('offers Propose constitution alongside Classify backlog when offerConstitution is true', async () => {
    fetchOnboarding.mockResolvedValueOnce({
      state: 'map_merged', action: { type: 'classify' },
      counts: BASE_COUNTS,
      mapPr: null,
      offerConstitution: true,
    })
    renderWizard()
    await screen.findByRole('button', { name: /classify backlog/i })
    fireEvent.click(screen.getByRole('button', { name: /propose constitution/i }))
    await waitFor(() => expect(proposeConstitution).toHaveBeenCalledWith('viberpit'))
  })

  it('offers only Propose constitution when live and offerConstitution is true', async () => {
    fetchOnboarding.mockResolvedValueOnce({
      state: 'live', action: { type: 'live' },
      counts: BASE_COUNTS,
      mapPr: null,
      offerConstitution: true,
    })
    renderWizard()
    fireEvent.click(await screen.findByRole('button', { name: /propose constitution/i }))
    await waitFor(() => expect(proposeConstitution).toHaveBeenCalledWith('viberpit'))
  })

  it('renders the server error inline under Propose constitution when it fails', async () => {
    fetchOnboarding.mockResolvedValueOnce({
      state: 'live', action: { type: 'live' },
      counts: BASE_COUNTS,
      mapPr: null,
      offerConstitution: true,
    })
    proposeConstitution.mockRejectedValueOnce(
      new ApiRequestError(409, { detail: { message: 'already ratified' } }))
    renderWizard()
    fireEvent.click(await screen.findByRole('button', { name: /propose constitution/i }))
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('already ratified')
    expect(alert).toHaveClass('text-danger')
  })
})
