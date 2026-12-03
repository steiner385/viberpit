import { act, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useConfig } from '@/api/hooks'
import { getNativeBridge, type NativeBridge } from './bridge'
import { resetNativeVoiceForTests, useNativeVoice } from './useNativeVoice'

vi.mock('@/api/hooks', () => ({ useConfig: vi.fn() }))
vi.mock('./bridge', () => ({ getNativeBridge: vi.fn() }))

const bridge = {
  capabilities: vi.fn(async () => '["voice"]'),
  startVoice: vi.fn(async () => {}),
  stopVoice: vi.fn(async () => {}),
  followSession: vi.fn(async () => {}),
  unfollowSession: vi.fn(async () => {}),
}

function serverConfig(voiceWatch: boolean | undefined) {
  const nativeApp = { apiLevel: 1, deviceTokens: true, deviceTokenMaxDays: 90, voiceWatch }
  vi.mocked(useConfig).mockReturnValue({ data: { nativeApp } } as unknown as ReturnType<typeof useConfig>)
}

beforeEach(() => {
  vi.clearAllMocks()
  resetNativeVoiceForTests()
  bridge.capabilities.mockResolvedValue('["voice"]')
  vi.mocked(getNativeBridge).mockReturnValue(bridge as unknown as NativeBridge)
  serverConfig(true)
})

afterEach(() => resetNativeVoiceForTests())

async function settled() {
  const hook = renderHook(() => useNativeVoice())
  await waitFor(() => expect(bridge.capabilities).toHaveBeenCalled())
  await act(async () => {})
  return hook
}

describe('useNativeVoice', () => {
  it('is available with the bridge, the "voice" capability and nativeApp.voiceWatch', async () => {
    const { result } = await settled()
    expect(result.current.available).toBe(true)
  })

  it('is unavailable without the capability', async () => {
    bridge.capabilities.mockResolvedValue('["notifications"]')
    const { result } = await settled()
    expect(result.current.available).toBe(false)
  })

  it('is unavailable when capabilities() fails', async () => {
    bridge.capabilities.mockRejectedValue(new Error('timed out'))
    const { result } = await settled()
    expect(result.current.available).toBe(false)
  })

  it('is unavailable, without asking the shell, when the server does not serve the watch', async () => {
    serverConfig(undefined)
    const { result } = renderHook(() => useNativeVoice())
    await act(async () => {})
    expect(result.current.available).toBe(false)
    expect(bridge.capabilities).not.toHaveBeenCalled()
  })

  it('is unavailable outside the app', async () => {
    vi.mocked(getNativeBridge).mockReturnValue(null)
    const { result } = renderHook(() => useNativeVoice())
    await act(async () => {})
    expect(result.current.available).toBe(false)
  })

  it('follow calls the bridge with (id, title) and remembers the followed session', async () => {
    const { result } = await settled()
    await act(() => result.current.follow('s1', 'Fix the build'))
    expect(bridge.followSession).toHaveBeenCalledWith('s1', 'Fix the build')
    expect(result.current.followedId).toBe('s1')
    await act(() => result.current.unfollow())
    expect(bridge.unfollowSession).toHaveBeenCalledWith()
    expect(result.current.followedId).toBeNull()
  })

  it('a refused follow is not remembered and rejects', async () => {
    bridge.followSession.mockRejectedValueOnce(new Error('could not follow'))
    const { result } = await settled()
    await act(async () => {
      await expect(result.current.follow('s1', 't')).rejects.toThrow('could not follow')
    })
    expect(result.current.followedId).toBeNull()
  })

  it('start and stop reach the bridge and track voice mode', async () => {
    const { result } = await settled()
    await act(() => result.current.start())
    expect(bridge.startVoice).toHaveBeenCalled()
    expect(result.current.voiceOn).toBe(true)
    await act(() => result.current.stop())
    expect(bridge.stopVoice).toHaveBeenCalled()
    expect(result.current.voiceOn).toBe(false)
  })
})
