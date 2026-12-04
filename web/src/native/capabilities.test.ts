import { afterEach, describe, expect, it, vi } from 'vitest'

const capabilities = vi.fn(async () => '[]')
vi.mock('./bridge', () => ({ getNativeBridge: () => ({ capabilities }) }))

import { hasNativeCapability, resetCapabilitiesForTests } from './capabilities'

afterEach(() => {
  resetCapabilitiesForTests()
  capabilities.mockReset()
})

describe('hasNativeCapability', () => {
  it('keeps a stable capability\'s yes for the page', async () => {
    capabilities.mockResolvedValue('["share"]')
    expect(await hasNativeCapability('share')).toBe(true)
    expect(await hasNativeCapability('share')).toBe(true)
    expect(capabilities).toHaveBeenCalledTimes(1)
  })

  it('re-asks a stable capability after a no', async () => {
    capabilities.mockResolvedValue('[]')
    expect(await hasNativeCapability('share')).toBe(false)
    capabilities.mockResolvedValue('["share"]')
    expect(await hasNativeCapability('share')).toBe(true)
  })

  it('re-asks a changeable capability even after a yes', async () => {
    capabilities.mockResolvedValue('["notifications"]')
    expect(await hasNativeCapability('notifications')).toBe(true)
    capabilities.mockResolvedValue('[]')
    expect(await hasNativeCapability('notifications')).toBe(false)
    expect(capabilities).toHaveBeenCalledTimes(2)
  })

  it('is false when the shell fails to answer', async () => {
    capabilities.mockRejectedValue(new Error('timed out'))
    expect(await hasNativeCapability('notifications')).toBe(false)
  })
})
