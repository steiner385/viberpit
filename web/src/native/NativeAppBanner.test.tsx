import { beforeEach, describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'

const config = vi.fn()
vi.mock('@/api/hooks', () => ({ useConfig: () => config() }))
const getBridge = vi.fn()
vi.mock('./bridge', async (orig) => ({ ...(await orig<object>()), getNativeBridge: () => getBridge() }))

import { NativeAppBanner } from './NativeAppBanner'

const COPY = /doesn't support the Android app's extra features yet/

beforeEach(() => { getBridge.mockReset(); config.mockReset() })

describe('NativeAppBanner', () => {
  it('shows with a bridge and no nativeApp', () => {
    getBridge.mockReturnValue({}); config.mockReturnValue({ data: {} })
    render(<NativeAppBanner />)
    expect(screen.getByText(COPY)).toBeTruthy()
  })
  it('hidden without a bridge', () => {
    getBridge.mockReturnValue(null); config.mockReturnValue({ data: {} })
    render(<NativeAppBanner />)
    expect(screen.queryByText(COPY)).toBeNull()
  })
  it('hidden when nativeApp present', () => {
    getBridge.mockReturnValue({}); config.mockReturnValue({ data: { nativeApp: { apiLevel: 1, deviceTokens: true, deviceTokenMaxDays: 90 } } })
    render(<NativeAppBanner />)
    expect(screen.queryByText(COPY)).toBeNull()
  })
  it('hidden while config loads', () => {
    getBridge.mockReturnValue({}); config.mockReturnValue({ data: undefined })
    render(<NativeAppBanner />)
    expect(screen.queryByText(COPY)).toBeNull()
  })
})
