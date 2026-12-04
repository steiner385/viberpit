import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  BRIDGE_TIMEOUT_MS, WEB_BRIDGE_VERSION, getNativeBridge, registerWebMethods, resetBridgeForTests,
} from './bridge'

const w = window as unknown as Record<string, unknown>

type Msg = { id: number; method: string; args: string[] }

/** A stand-in for the object `addWebMessageListener` injects; `answer` plays the shell. */
function fakePort(answer: (m: Msg) => unknown = () => undefined) {
  const sent: Msg[] = []
  const port = {
    onmessage: null as ((e: { data: unknown }) => void) | null,
    postMessage: vi.fn((raw: string) => {
      const m = JSON.parse(raw) as Msg
      sent.push(m)
      const reply = answer(m)
      if (reply !== undefined) queueMicrotask(() => port.onmessage?.({ data: JSON.stringify(reply) }))
    }),
  }
  w.ViberPitAndroid = port
  return { port, sent, push: (msg: unknown) => port.onmessage?.({ data: JSON.stringify(msg) }) }
}

afterEach(() => {
  delete w.ViberPitAndroid
  resetBridgeForTests()
  vi.useRealTimers()
})

describe('getNativeBridge', () => {
  it('is null without the global', () => expect(getNativeBridge()).toBeNull())
  it('is null when the global is not a message port', () => {
    w.ViberPitAndroid = { bridgeVersion: () => '1' }
    expect(getNativeBridge()).toBeNull()
  })
  it('returns one wrapper per port', () => {
    fakePort()
    expect(getNativeBridge()).toBe(getNativeBridge())
  })
})

describe('message transport', () => {
  it('sends {id, method, args} and resolves with the reply result', async () => {
    const { sent } = fakePort((m) => ({ id: m.id, result: m.method === 'bridgeVersion' ? '1' : 'false' }))
    const b = getNativeBridge()!
    await expect(b.bridgeVersion()).resolves.toBe('1')
    await expect(b.hasDeviceToken()).resolves.toBe('false')
    expect(sent.map((m) => m.method)).toEqual(['bridgeVersion', 'hasDeviceToken'])
    expect(new Set(sent.map((m) => m.id)).size).toBe(2)
  })

  it('passes arguments in order', async () => {
    const { sent } = fakePort((m) => ({ id: m.id, result: null }))
    await getNativeBridge()!.storeDeviceToken('tid', 'ccas2:abc')
    expect(sent[0]).toMatchObject({ method: 'storeDeviceToken', args: ['tid', 'ccas2:abc'] })
  })

  it('matches replies to calls by id, in any order', async () => {
    const held: Msg[] = []
    const { push } = fakePort((m) => { held.push(m) })
    const b = getNativeBridge()!
    const v = b.bridgeVersion()
    const h = b.hasDeviceToken()
    push({ id: held[1].id, result: 'true' })
    push({ id: held[0].id, result: '1' })
    await expect(v).resolves.toBe('1')
    await expect(h).resolves.toBe('true')
  })

  it('rejects on an error reply', async () => {
    fakePort((m) => ({ id: m.id, error: 'invalid token argument' }))
    await expect(getNativeBridge()!.storeDeviceToken('', '')).rejects.toThrow('invalid token argument')
  })

  it('rejects after the timeout when the shell never answers', async () => {
    vi.useFakeTimers()
    fakePort()
    const p = getNativeBridge()!.hasDeviceToken()
    vi.advanceTimersByTime(BRIDGE_TIMEOUT_MS)
    await expect(p).rejects.toThrow(/timed out/)
  })

  it('ignores unparseable and unknown messages', async () => {
    const { port, push } = fakePort()
    getNativeBridge()
    expect(() => port.onmessage?.({ data: 'not json' })).not.toThrow()
    expect(() => push({ id: 999, result: 'x' })).not.toThrow()
  })
})

describe('WEB_BRIDGE_VERSION', () => {
  it('is 1', () => expect(WEB_BRIDGE_VERSION).toBe(1))
})

describe('registerWebMethods', () => {
  it('routes pushed same-origin paths and ignores everything else', () => {
    const { push } = fakePort()
    const nav = vi.fn()
    registerWebMethods(nav)
    for (const bad of ['https://evil.example/x', '//evil.example/x', '/\\evil.example', '/\t/evil.example', 'sessions/abc', 42]) {
      push({ method: 'navigate', args: [bad] })
    }
    push({ method: 'other', args: ['/a'] })
    expect(nav).not.toHaveBeenCalled()
    push({ method: 'navigate', args: ['/sessions/abc?x=1#y'] })
    expect(nav).toHaveBeenCalledWith('/sessions/abc?x=1#y')
  })
  it('logs, never throws, when navigation fails', () => {
    const { push } = fakePort()
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    registerWebMethods(() => { throw new Error('boom') })
    expect(() => push({ method: 'navigate', args: ['/a'] })).not.toThrow()
    expect(warn).toHaveBeenCalled()
    warn.mockRestore()
  })
  it('stops routing after cleanup', () => {
    const { push } = fakePort()
    const nav = vi.fn()
    const off = registerWebMethods(nav)
    off()
    push({ method: 'navigate', args: ['/a'] })
    expect(nav).not.toHaveBeenCalled()
  })
  it('calls the shareReady handler on a pushed shareReady', () => {
    const { push } = fakePort()
    const shareReady = vi.fn()
    registerWebMethods(vi.fn(), { shareReady })
    push({ method: 'shareReady', args: [] })
    expect(shareReady).toHaveBeenCalledTimes(1)
  })
  it('calls the deviceTokenNeeded handler on a pushed deviceTokenNeeded', () => {
    const { push } = fakePort()
    const deviceTokenNeeded = vi.fn()
    const shareReady = vi.fn()
    registerWebMethods(vi.fn(), { shareReady, deviceTokenNeeded })
    push({ method: 'deviceTokenNeeded', args: [] })
    expect(deviceTokenNeeded).toHaveBeenCalledTimes(1)
    expect(shareReady).not.toHaveBeenCalled()
  })
  it('ignores a pushed shareReady with no handler', () => {
    const { push } = fakePort()
    const nav = vi.fn()
    registerWebMethods(nav)
    expect(() => push({ method: 'shareReady', args: [] })).not.toThrow()
    expect(nav).not.toHaveBeenCalled()
  })
  it('stops calling shareReady after cleanup', () => {
    const { push } = fakePort()
    const shareReady = vi.fn()
    const off = registerWebMethods(vi.fn(), { shareReady })
    off()
    push({ method: 'shareReady', args: [] })
    expect(shareReady).not.toHaveBeenCalled()
  })
})
