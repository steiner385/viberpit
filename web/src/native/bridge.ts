/**
 * The web half of the Android WebView bridge. `window.ViberPitAndroid` is the
 * only web↔native seam; `android/bridge-contract.json` is its single source of
 * truth (read by `contract.test.ts` here and by the Kotlin tests).
 *
 * Transport: the shell exposes the object with `addWebMessageListener`, which
 * Chromium injects only into frames on the server's own origin. Calls are JSON
 * messages `{id, method, args}` answered with `{id, result}` or `{id, error}`;
 * the shell pushes `{method, args}` (no id) to call a web method.
 */

/** Must equal the contract `version` and the server's `NATIVE_APP_API_LEVEL`. */
export const WEB_BRIDGE_VERSION = 1

/** Must equal the contract `transport`. */
export const BRIDGE_TRANSPORT = 'webMessageListener'

/** How long a native call may take before its promise rejects. */
export const BRIDGE_TIMEOUT_MS = 5000

/** Native methods (contract `nativeMethods`), async over the message transport. */
export interface NativeBridge {
  bridgeVersion(): Promise<string>
  /** JSON array of capability names, e.g. `[]` or `["notifications"]`. */
  capabilities(): Promise<string>
  storeDeviceToken(tokenId: string, token: string): Promise<void>
  /**
   * `"true"` / `"false"`. Rejects when the shell cannot read its store (a transient
   * Keystore failure): that is not "no token", so the handshake must not mint.
   */
  hasDeviceToken(): Promise<string>
  /*
   * Voice (capability "voice", and only when the server reports
   * `nativeApp.voiceWatch`). Each rejects when the shell refused it.
   */
  /** Start the voice loop (may open the app's permission screen instead, and reject). */
  startVoice(): Promise<void>
  /** Turn the voice loop off; a followed session stays followed. */
  stopVoice(): Promise<void>
  /** Follow one session with a live progress notification; replaces any earlier follow. */
  followSession(sessionId: string, title: string): Promise<void>
  unfollowSession(): Promise<void>
}

/** The object `addWebMessageListener` injects. */
interface NativePort {
  postMessage(message: string): void
  onmessage: ((event: { data: unknown }) => void) | null
}

declare global {
  interface Window {
    ViberPitAndroid?: NativePort
  }
}

type Pending = { resolve: (v: unknown) => void; reject: (e: Error) => void; timer: ReturnType<typeof setTimeout> }

let connected: { port: NativePort; bridge: NativeBridge } | null = null
let webNavigate: ((path: string) => void) | null = null

function connect(port: NativePort): NativeBridge {
  const pending = new Map<number, Pending>()
  let nextId = 0
  port.onmessage = (event) => {
    let msg: { id?: unknown; result?: unknown; error?: unknown; method?: unknown; args?: unknown }
    try {
      msg = JSON.parse(String(event.data)) as typeof msg
    } catch {
      return
    }
    if (typeof msg.id === 'number') {
      const p = pending.get(msg.id)
      if (!p) return
      pending.delete(msg.id)
      clearTimeout(p.timer)
      if ('error' in msg) p.reject(new Error(String(msg.error)))
      else p.resolve(msg.result)
      return
    }
    if (msg.method === 'navigate' && Array.isArray(msg.args)) webNavigate?.(msg.args[0] as string)
  }
  const call = (method: string, ...args: string[]) =>
    new Promise<unknown>((resolve, reject) => {
      const id = ++nextId
      const timer = setTimeout(() => {
        pending.delete(id)
        reject(new Error(`native ${method} timed out`))
      }, BRIDGE_TIMEOUT_MS)
      pending.set(id, { resolve, reject, timer })
      try {
        port.postMessage(JSON.stringify({ id, method, args }))
      } catch (err) {
        pending.delete(id)
        clearTimeout(timer)
        reject(err instanceof Error ? err : new Error(String(err)))
      }
    })
  return {
    bridgeVersion: async () => String(await call('bridgeVersion')),
    capabilities: async () => String(await call('capabilities')),
    storeDeviceToken: async (tokenId, token) => { await call('storeDeviceToken', tokenId, token) },
    hasDeviceToken: async () => String(await call('hasDeviceToken')),
    startVoice: async () => { await call('startVoice') },
    stopVoice: async () => { await call('stopVoice') },
    followSession: async (sessionId, title) => { await call('followSession', sessionId, title) },
    unfollowSession: async () => { await call('unfollowSession') },
  }
}

/**
 * The bridge, or null outside the Android app. One wrapper per injected port
 * (it owns the port's `onmessage`). Check `bridgeVersion()` before relying on
 * a method newer than version 1.
 */
export function getNativeBridge(): NativeBridge | null {
  const port = typeof window === 'undefined' ? undefined : window.ViberPitAndroid
  if (!port || typeof port.postMessage !== 'function') return null
  if (connected?.port !== port) connected = { port, bridge: connect(port) }
  return connected.bridge
}

/** Handle the shell's web methods (contract `webMethods`); only same-origin paths navigate. */
export function registerWebMethods(nav: (path: string) => void): () => void {
  const handler = (path: string) => {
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
  }
  webNavigate = handler
  getNativeBridge() // attach the port's onmessage even before any native call
  return () => { if (webNavigate === handler) webNavigate = null }
}

/** Test seam: drop the cached port wrapper and web-method handler. */
export function resetBridgeForTests(): void {
  connected = null
  webNavigate = null
}
