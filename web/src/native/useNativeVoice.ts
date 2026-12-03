import { useEffect, useState, useSyncExternalStore } from 'react'
import { useConfig } from '@/api/hooks'
import { getNativeBridge } from './bridge'

export interface NativeVoice {
  /** The bridge exists, it reports `"voice"`, and the server serves the watch (`nativeApp.voiceWatch`). */
  available: boolean
  /**
   * The session this page followed, or null. The shell does not report its
   * follow back, so this is forgotten on reload and not cleared when a
   * followed session finishes; following again simply replaces the follow.
   */
  followedId: string | null
  /** Whether this page last turned voice mode on (same caveat as `followedId`). */
  voiceOn: boolean
  start(): Promise<void>
  stop(): Promise<void>
  follow(sessionId: string, title: string): Promise<void>
  unfollow(): Promise<void>
}

/** One answer per page load once the shell said yes; a no or a failure is asked again. */
let voiceCapability: Promise<boolean> | null = null

function hasVoiceCapability(): Promise<boolean> {
  const bridge = getNativeBridge()
  if (!bridge) return Promise.resolve(false)
  if (voiceCapability) return voiceCapability
  const asked = bridge.capabilities()
    .then((raw) => {
      const caps = JSON.parse(raw) as unknown
      return Array.isArray(caps) && caps.includes('voice')
    })
    .catch(() => false)
    .then((yes) => {
      if (!yes && voiceCapability === asked) voiceCapability = null
      return yes
    })
  voiceCapability = asked
  return asked
}

/** Page-wide so every menu and the settings button agree. */
let state = { followedId: null as string | null, voiceOn: false }
const listeners = new Set<() => void>()

function setState(next: Partial<typeof state>) {
  state = { ...state, ...next }
  listeners.forEach((l) => l())
}

function subscribe(listener: () => void) {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

/** Test seam: forget the capability answer and the page's follow / voice state. */
export function resetNativeVoiceForTests(): void {
  voiceCapability = null
  state = { followedId: null, voiceOn: false }
}

function requireBridge() {
  const bridge = getNativeBridge()
  if (!bridge) throw new Error('not in the Android app')
  return bridge
}

const actions = {
  async start() {
    const bridge = requireBridge()
    await bridge.startVoice()
    setState({ voiceOn: true })
  },
  async stop() {
    const bridge = requireBridge()
    await bridge.stopVoice()
    setState({ voiceOn: false })
  },
  async follow(sessionId: string, title: string) {
    const bridge = requireBridge()
    await bridge.followSession(sessionId, title)
    setState({ followedId: sessionId })
  },
  async unfollow() {
    const bridge = requireBridge()
    await bridge.unfollowSession()
    setState({ followedId: null })
  },
}

/**
 * The Android app's voice loop and session follow. Lives in the lazy native
 * chunk: mount it only behind `inNativeApp()`. Calls reject when the shell
 * refuses them; callers decide what to show.
 */
export function useNativeVoice(): NativeVoice {
  const { data: config } = useConfig()
  const served = !!config?.nativeApp?.voiceWatch
  const [capable, setCapable] = useState(false)
  const snapshot = useSyncExternalStore(subscribe, () => state)

  useEffect(() => {
    if (!served) return
    let live = true
    void hasVoiceCapability().then((yes) => { if (live) setCapable(yes) })
    return () => { live = false }
  }, [served])

  return { available: served && capable, ...snapshot, ...actions }
}
