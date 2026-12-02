/**
 * The web half of the Android WebView bridge. `window.ViberPitAndroid` is the
 * only web↔native seam; `android/bridge-contract.json` is its single source of
 * truth (read by `contract.test.ts` here and by the Kotlin tests).
 */

/** Must equal the contract `version` and the server's `NATIVE_APP_API_LEVEL`. */
export const WEB_BRIDGE_VERSION = 1

/** Native `@JavascriptInterface` methods — all return strings. */
export interface NativeBridge {
  bridgeVersion(): string
  /** JSON-encoded capability map. */
  capabilities(): string
  storeDeviceToken(tokenId: string, token: string): void
  /** `"true"` / `"false"`. */
  hasDeviceToken(): string
}

declare global {
  interface Window {
    ViberPitAndroid?: NativeBridge
    ViberPitWeb?: { navigate: (path: string) => void }
  }
}

/** The bridge, or null outside the Android app or when the shell is too old. */
export function getNativeBridge(): NativeBridge | null {
  const bridge = typeof window === 'undefined' ? undefined : window.ViberPitAndroid
  if (!bridge) return null
  try {
    return Number.parseInt(bridge.bridgeVersion(), 10) >= 1 ? bridge : null
  } catch {
    return null
  }
}

/** The feature level both sides understand. */
export function negotiatedLevel(serverApiLevel: number, shellVersion: number): number {
  return Math.min(serverApiLevel, shellVersion)
}

/** Expose `window.ViberPitWeb` for the native shell; only same-origin paths navigate. */
export function registerWebMethods(nav: (path: string) => void): void {
  window.ViberPitWeb = {
    navigate: (path: string) => {
      try {
        if (typeof path !== 'string' || !path.startsWith('/')) return
        // Resolve like the browser would: `/\evil.example` and `/<TAB>/evil.example`
        // both parse to another origin, which a startsWith check cannot see.
        const url = new URL(path, window.location.origin)
        if (url.origin !== window.location.origin) return
        nav(url.pathname + url.search + url.hash)
      } catch (err) {
        console.warn('native navigate failed', err)
      }
    },
  }
}
