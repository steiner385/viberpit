import { describe, it, expect, beforeEach, vi } from 'vitest'
import { render, screen, fireEvent, within, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { BrowsersResponse } from '@/api/browsers'

let listing: BrowsersResponse

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return {
    ...actual,
    api: {
      get: vi.fn(async (path: string): Promise<unknown> => {
        if (path.startsWith('/browsers')) return listing
        throw new Error(`unexpected GET ${path}`)
      }),
      post: vi.fn(),
      put: vi.fn(async () => listing),
      patch: vi.fn(),
      del: vi.fn(async () => listing),
    },
  }
})

import { api } from '@/api/client'
import { BrowserSection } from './BrowserSection'

const NOW = Date.now()
const base: BrowsersResponse = {
  enabled: true, probedAt: '2026-12-19T10:00:00Z', errors: {}, preferred: null,
  browsers: [
    { deviceId: 'd1', name: 'Chrome on Mac', osPlatform: 'darwin', connectedAt: NOW - 5 * 60_000, account: 'work' },
    { deviceId: 'd2', name: 'Chrome on Linux', osPlatform: 'linux', connectedAt: NOW - 3 * 3600_000, account: 'home' },
  ],
}

function mount() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={qc}><BrowserSection /></QueryClientProvider>)
}

beforeEach(() => {
  vi.clearAllMocks()
  listing = structuredClone(base)
})

describe('BrowserSection', () => {
  it('says so when Claude in Chrome is off', async () => {
    listing = { ...base, enabled: false, browsers: [] }
    mount()
    expect(await screen.findByText('Claude in Chrome is off on this server.')).toBeTruthy()
  })

  it('shows the empty state with a link to the extension', async () => {
    listing = { ...base, browsers: [] }
    mount()
    expect(await screen.findByText(/No browsers connected\. Install the Claude extension and sign in with one of your accounts\./)).toBeTruthy()
    expect(screen.getByRole('link', { name: /claude\.ai\/chrome|Claude extension|Get the extension/i }).getAttribute('href')).toBe('https://claude.ai/chrome')
  })

  it('groups browsers by account with name, platform and connected time', async () => {
    mount()
    const work = (await screen.findByRole('group', { name: 'work' }))
    expect(within(work).getByText('Chrome on Mac')).toBeTruthy()
    expect(within(work).getByText(/darwin/)).toBeTruthy()
    expect(within(work).getByText(/connected 5m ago/)).toBeTruthy()
    const home = screen.getByRole('group', { name: 'home' })
    expect(within(home).getByText('Chrome on Linux')).toBeTruthy()
  })

  it('"Use as preferred" PUTs the browser', async () => {
    mount()
    const work = await screen.findByRole('group', { name: 'work' })
    fireEvent.click(within(work).getByRole('button', { name: /Use Chrome on Mac as preferred/ }))
    await waitFor(() => expect(api.put).toHaveBeenCalledWith('/browsers/preferred', { deviceId: 'd1', account: 'work' }))
  })

  it('marks the preferred row with a badge and its label, and saves a trimmed label', async () => {
    listing = { ...base, preferred: { deviceId: 'd1', account: 'work', label: 'Desk', online: true } }
    mount()
    const work = await screen.findByRole('group', { name: 'work' })
    expect(within(work).getByText('Preferred')).toBeTruthy()
    const input = within(work).getByLabelText('Label') as HTMLInputElement
    expect(input.value).toBe('Desk')
    expect(input.maxLength).toBe(60)
    expect(within(work).queryByText('Chrome on Mac')).toBeNull()
    fireEvent.change(input, { target: { value: '  Laptop  ' } })
    fireEvent.click(within(work).getByRole('button', { name: 'Save label' }))
    await waitFor(() => expect(api.put).toHaveBeenCalledWith('/browsers/preferred', { deviceId: 'd1', account: 'work', label: 'Laptop' }))
  })

  it('warns when the preferred browser is offline', async () => {
    listing = { ...base, preferred: { deviceId: 'gone', account: 'work', label: null, online: false } }
    mount()
    expect(await screen.findByText('Preferred browser offline')).toBeTruthy()
  })

  it('clears the preferred browser', async () => {
    listing = { ...base, preferred: { deviceId: 'd1', account: 'work', label: null, online: true } }
    mount()
    fireEvent.click(await screen.findByRole('button', { name: 'Clear preferred' }))
    await waitFor(() => expect(api.del).toHaveBeenCalledWith('/browsers/preferred'))
  })

  it('shows a probe error as a muted line under its account, and omits empty accounts', async () => {
    listing = { ...base, errors: { home: 'bridge timed out', idle: 'x' } }
    mount()
    const home = await screen.findByRole('group', { name: 'home' })
    expect(within(home).getByText('bridge timed out')).toBeTruthy()
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('Refresh re-queries with refresh=1', async () => {
    mount()
    await screen.findByRole('group', { name: 'work' })
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
    await waitFor(() => expect(api.get).toHaveBeenCalledWith('/browsers?refresh=1'))
  })
})
