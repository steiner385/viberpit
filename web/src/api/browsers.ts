import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from './client'

/** A Chrome browser connected through the Claude extension, under one account. */
export interface BrowserRow {
  deviceId: string
  name: string
  osPlatform: string
  /** Epoch milliseconds. */
  connectedAt: number
  account: string
}

export interface PreferredBrowser {
  deviceId: string
  account: string
  label: string | null
  online: boolean
}

/** `GET /api/browsers` — also the answer of both preferred-browser mutations. */
export interface BrowsersResponse {
  enabled: boolean
  probedAt: string | null
  browsers: BrowserRow[]
  /** Per-account probe failures, keyed by account. */
  errors: Record<string, string>
  preferred: PreferredBrowser | null
}

const BROWSERS_KEY = ['browsers'] as const

export function useBrowsers() {
  return useQuery({
    queryKey: BROWSERS_KEY,
    queryFn: () => api.get<BrowsersResponse>('/browsers?refresh=0'),
  })
}

/** Re-probe every account (`?refresh=1`) and replace the cached listing with the answer. */
export function useRefreshBrowsers() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: () => api.get<BrowsersResponse>('/browsers?refresh=1'),
    onSuccess: (data) => qc.setQueryData(BROWSERS_KEY, data),
  })
}

export function useSetPreferredBrowser() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (body: { deviceId: string; account: string; label?: string }) =>
      api.put<BrowsersResponse>('/browsers/preferred', body),
    onSuccess: () => qc.invalidateQueries({ queryKey: BROWSERS_KEY }),
  })
}

export function useClearPreferredBrowser() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: () => api.del<BrowsersResponse>('/browsers/preferred'),
    onSuccess: () => qc.invalidateQueries({ queryKey: BROWSERS_KEY }),
  })
}
