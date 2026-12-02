import { useEffect } from 'react'
import { api } from '@/api/client'
import { useConfig } from '@/api/hooks'
import type { MintedToken } from '@/api/displayTokens'
import { getNativeBridge } from './bridge'

/** "ViberPit Android (Pixel 8)" from the WebView user agent; never empty. */
function deviceLabel(): string {
  const model = /Android [^;]*; ([^;)]+)/.exec(navigator.userAgent)?.[1]?.trim()
  return model ? `ViberPit Android (${model})` : 'ViberPit Android'
}

/** Module-level so a remount of the shell mid-mint cannot mint twice. */
let attempted = false

/** Test seam: forget that this page load already attempted the handshake. */
export function resetHandshakeForTests(): void { attempted = false }

/**
 * Hand the native shell a device-scoped token once per page load, when the
 * server supports it and the shell has none. Failures are logged, never thrown.
 */
export function useDeviceTokenHandshake(): void {
  const { data: config } = useConfig()
  const native = config?.nativeApp
  const eligible = !!native?.deviceTokens
  const maxDays = native?.deviceTokenMaxDays

  useEffect(() => {
    if (attempted || !eligible || maxDays === undefined) return
    const bridge = getNativeBridge()
    if (!bridge) return
    attempted = true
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
      }
    })()
  }, [eligible, maxDays])
}
