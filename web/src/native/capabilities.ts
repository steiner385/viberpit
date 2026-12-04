import { getNativeBridge } from './bridge'

/**
 * Capabilities the shell fixes at launch, so a yes holds for the page. Anything
 * else may change under us (`"notifications"` is present only while UnifiedPush
 * registration is Active) and is asked again on every call.
 */
const STABLE = new Set(['share', 'voice'])

/** Per stable capability name: one answer per page load once the shell said yes. */
const asked = new Map<string, Promise<boolean>>()

/**
 * Does the shell report capability `name` (contract `capabilities()`)? False
 * outside the app. A stable capability's yes is kept for the page; a no, a
 * failure, or any changeable capability is asked again.
 */
export function hasNativeCapability(name: string): Promise<boolean> {
  const bridge = getNativeBridge()
  if (!bridge) return Promise.resolve(false)
  const cached = asked.get(name)
  if (cached) return cached
  const ask = bridge.capabilities()
    .then((raw) => {
      const caps = JSON.parse(raw) as unknown
      return Array.isArray(caps) && caps.includes(name)
    })
    .catch(() => false)
  if (!STABLE.has(name)) return ask
  const answer: Promise<boolean> = ask.then((yes) => {
    if (!yes && asked.get(name) === answer) asked.delete(name)
    return yes
  })
  asked.set(name, answer)
  return answer
}

/** Test seam: forget every answer. */
export function resetCapabilitiesForTests(): void {
  asked.clear()
}
