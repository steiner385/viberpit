import { afterEach, describe, expect, it, vi } from 'vitest'
import { WEB_BRIDGE_VERSION, getNativeBridge, negotiatedLevel, registerWebMethods } from './bridge'

const w = window as unknown as Record<string, unknown>
const fake = (version: string) => ({
  bridgeVersion: () => version, capabilities: () => '{}',
  storeDeviceToken: vi.fn(), hasDeviceToken: () => 'false',
})

afterEach(() => { delete w.ViberPitAndroid; delete w.ViberPitWeb })

describe('getNativeBridge', () => {
  it('is null without the global', () => expect(getNativeBridge()).toBeNull())
  it('is null when bridgeVersion() is "0"', () => {
    w.ViberPitAndroid = fake('0')
    expect(getNativeBridge()).toBeNull()
  })
  it('is null when bridgeVersion() throws', () => {
    w.ViberPitAndroid = { bridgeVersion: () => { throw new Error('x') } }
    expect(getNativeBridge()).toBeNull()
  })
  it('returns the bridge at version >= 1', () => {
    const b = fake('1')
    w.ViberPitAndroid = b
    expect(getNativeBridge()).toBe(b)
  })
})

describe('negotiatedLevel', () => {
  it('is the min of the two', () => {
    expect(negotiatedLevel(1, 3)).toBe(1)
    expect(negotiatedLevel(4, 2)).toBe(2)
  })
  it('web version is 1', () => expect(WEB_BRIDGE_VERSION).toBe(1))
})

describe('registerWebMethods', () => {
  it('routes same-origin paths and ignores everything else', () => {
    const nav = vi.fn()
    registerWebMethods(nav)
    const web = w.ViberPitWeb as { navigate: (p: string) => void }
    for (const bad of ['https://evil.example/x', '//evil.example/x', '/\\evil.example', '/\t/evil.example', 'sessions/abc']) {
      web.navigate(bad)
    }
    expect(nav).not.toHaveBeenCalled()
    web.navigate('/sessions/abc?x=1#y')
    expect(nav).toHaveBeenCalledWith('/sessions/abc?x=1#y')
  })
  it('logs, never throws, when navigation fails', () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    registerWebMethods(() => { throw new Error('boom') })
    const web = w.ViberPitWeb as { navigate: (p: string) => void }
    expect(() => web.navigate('/a')).not.toThrow()
    expect(warn).toHaveBeenCalled()
    warn.mockRestore()
  })
})
