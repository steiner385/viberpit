import { useEffect, useSyncExternalStore } from 'react'
import { api } from '@/api/client'
import { useConfig } from '@/api/hooks'
import type { MintedToken } from '@/api/displayTokens'
import { getNativeBridge } from './bridge'

/** "ViberPit Android (Pixel 8)" from the WebView user agent; never empty. */
function deviceLabel(): string {
  const model = /Android [^;]*; ([^;)]+)/.exec(navigator.userAgent)?.[1]?.trim()
  return model ? `ViberPit Android (${model})` : 'ViberPit Android'
}

/*
 * Module-level so a remount of the shell mid-mint cannot mint twice. `generation` counts the
 * shell's `deviceTokenNeeded` nudges: each one allows one more attempt in this page load.
 */
let generation = 0
let attemptedGeneration = -1
let inFlight = false
const listeners = new Set<() => void>()

/** Test seam: forget that this page load already attempted the handshake. */
export function resetHandshakeForTests(): void {
  generation = 0
  attemptedGeneration = -1
  inFlight = false
}

/**
 * The shell's `deviceTokenNeeded` nudge: a background 401 cleared its token while this page
 * stayed open. Re-runs the handshake once, without a reload.
 */
export function requestDeviceTokenHandshake(): void {
  generation += 1
  for (const l of listeners) l()
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

/**
 * Hand the native shell a device-scoped token once per page load (and once per
 * `deviceTokenNeeded` nudge), when the server supports it and the shell has none.
 * Failures are logged, never thrown.
 */
export function useDeviceTokenHandshake(): void {
  const { data: config } = useConfig()
  const native = config?.nativeApp
  const eligible = !!native?.deviceTokens
  const maxDays = native?.deviceTokenMaxDays
  const wanted = useSyncExternalStore(subscribe, () => generation)

  useEffect(() => {
    // In flight: that attempt stores a token, so this nudge has nothing left to do.
    if (attemptedGeneration === wanted || inFlight || !eligible || maxDays === undefined) return
    const bridge = getNativeBridge()
    if (!bridge) return
    attemptedGeneration = wanted
    inFlight = true
    void (async () => {
      try {
        if (!(Number.parseInt(await bridge.bridgeVersion(), 10) >= 1)) return // NaN too
        if ((await bridge.hasDeviceToken()) !== 'false') return
        const minted = await api.post<MintedToken>('/assistant/tokens', {
          scope: 'device', label: deviceLabel(), ttlDays: maxDays,
        })
        await bridge.storeDeviceToken(minted.id, minted.token)
      } catch (err) {
        console.warn('device-token handshake failed', err)
      } finally {
        inFlight = false
      }
    })()
  }, [eligible, maxDays, wanted])
}
