import { beforeEach, describe, expect, it, vi } from 'vitest'
import { renderHook, waitFor } from '@testing-library/react'

const post = vi.fn()
vi.mock('@/api/client', () => ({ api: { post: (...a: unknown[]) => post(...a) } }))
const config = vi.fn()
vi.mock('@/api/hooks', () => ({ useConfig: () => config() }))
const getBridge = vi.fn()
vi.mock('./bridge', async (orig) => ({ ...(await orig<object>()), getNativeBridge: () => getBridge() }))

import { act } from 'react'
import { requestDeviceTokenHandshake, resetHandshakeForTests, useDeviceTokenHandshake } from './useDeviceTokenHandshake'

const bridge = (has: string, version = '1') => ({
  bridgeVersion: () => Promise.resolve(version),
  storeDeviceToken: vi.fn(() => Promise.resolve()),
  hasDeviceToken: () => Promise.resolve(has),
})
const eligible = { data: { nativeApp: { apiLevel: 1, deviceTokens: true, deviceTokenMaxDays: 90 } } }

beforeEach(() => {
  resetHandshakeForTests()
  post.mockReset(); config.mockReset(); getBridge.mockReset()
  post.mockResolvedValue({ id: 'tid', token: 'ccas2:abc' })
})

describe('useDeviceTokenHandshake', () => {
  it('mints once and stores when eligible', async () => {
    const b = bridge('false')
    getBridge.mockReturnValue(b); config.mockReturnValue(eligible)
    const { rerender } = renderHook(() => useDeviceTokenHandshake())
    await waitFor(() => expect(b.storeDeviceToken).toHaveBeenCalledWith('tid', 'ccas2:abc'))
    rerender()
    expect(post).toHaveBeenCalledTimes(1)
    const [path, body] = post.mock.calls[0]
    expect(path).toBe('/assistant/tokens')
    expect(body).toMatchObject({ scope: 'device', ttlDays: 90 })
    expect(body.label.length).toBeGreaterThan(0)
  })

  it.each([
    ['no bridge', null, eligible],
    ['nativeApp absent', bridge('false'), { data: {} }],
    ['deviceTokens false', bridge('false'), { data: { nativeApp: { apiLevel: 1, deviceTokens: false, deviceTokenMaxDays: 90 } } }],
    ['already has token', bridge('true'), eligible],
    ['shell bridge version 0', bridge('false', '0'), eligible],
    ['shell bridge version unparseable', bridge('false', ''), eligible],
    ['config loading', bridge('false'), { data: undefined }],
  ])('does nothing: %s', async (_n, b, cfg) => {
    getBridge.mockReturnValue(b); config.mockReturnValue(cfg)
    renderHook(() => useDeviceTokenHandshake())
    await new Promise((r) => setTimeout(r, 10))
    expect(post).not.toHaveBeenCalled()
  })

  it('mints once across two mounts', async () => {
    const b = bridge('false')
    post.mockImplementation(() => new Promise((r) => setTimeout(() => r({ id: 'tid', token: 't' }), 20)))
    getBridge.mockReturnValue(b); config.mockReturnValue(eligible)
    const a = renderHook(() => useDeviceTokenHandshake())
    a.unmount()
    renderHook(() => useDeviceTokenHandshake())
    await waitFor(() => expect(b.storeDeviceToken).toHaveBeenCalled())
    expect(post).toHaveBeenCalledTimes(1)
  })

  it('swallows a 403 from mint', async () => {
    const b = bridge('false')
    post.mockRejectedValue(new Error('403'))
    getBridge.mockReturnValue(b); config.mockReturnValue(eligible)
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    renderHook(() => useDeviceTokenHandshake())
    await waitFor(() => expect(post).toHaveBeenCalled())
    await waitFor(() => expect(warn).toHaveBeenCalled())
    expect(b.storeDeviceToken).not.toHaveBeenCalled()
    warn.mockRestore()
  })

  it('swallows a native error from hasDeviceToken without minting', async () => {
    const b = { ...bridge('false'), hasDeviceToken: () => Promise.reject(new Error('native storage unavailable')) }
    getBridge.mockReturnValue(b); config.mockReturnValue(eligible)
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    renderHook(() => useDeviceTokenHandshake())
    await waitFor(() => expect(warn).toHaveBeenCalled())
    expect(post).not.toHaveBeenCalled()
    warn.mockRestore()
  })

  it('mints again on a deviceTokenNeeded nudge, without a remount', async () => {
    let has = 'false'
    const b = { ...bridge('false'), hasDeviceToken: () => Promise.resolve(has) }
    b.storeDeviceToken.mockImplementation(() => { has = 'true'; return Promise.resolve() })
    getBridge.mockReturnValue(b); config.mockReturnValue(eligible)
    renderHook(() => useDeviceTokenHandshake())
    await waitFor(() => expect(b.storeDeviceToken).toHaveBeenCalledTimes(1))
    // A background 401 cleared the shell's token; the shell nudges.
    has = 'false'
    post.mockResolvedValue({ id: 'tid2', token: 'ccas2:def' })
    act(() => requestDeviceTokenHandshake())
    await waitFor(() => expect(b.storeDeviceToken).toHaveBeenLastCalledWith('tid2', 'ccas2:def'))
    expect(post).toHaveBeenCalledTimes(2)
  })

  it('a nudge while a mint is in flight does not mint twice', async () => {
    const b = bridge('false')
    let finish: (v: { id: string; token: string }) => void = () => {}
    post.mockImplementation(() => new Promise((r) => { finish = r }))
    getBridge.mockReturnValue(b); config.mockReturnValue(eligible)
    renderHook(() => useDeviceTokenHandshake())
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1))
    act(() => requestDeviceTokenHandshake())
    finish({ id: 'tid', token: 't' })
    await waitFor(() => expect(b.storeDeviceToken).toHaveBeenCalled())
    await new Promise((r) => setTimeout(r, 10))
    expect(post).toHaveBeenCalledTimes(1)
  })
})
