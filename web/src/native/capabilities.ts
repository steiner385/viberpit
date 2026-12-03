import { getNativeBridge } from './bridge'

/** Per capability name: one answer per page load once the shell said yes. */
const asked = new Map<string, Promise<boolean>>()

/**
 * Does the shell report capability `name` (contract `capabilities()`)? False
 * outside the app. A yes is kept for the page; a no or a failure is asked again.
 */
export function hasNativeCapability(name: string): Promise<boolean> {
  const bridge = getNativeBridge()
  if (!bridge) return Promise.resolve(false)
  const cached = asked.get(name)
  if (cached) return cached
  const answer = bridge.capabilities()
    .then((raw) => {
      const caps = JSON.parse(raw) as unknown
      return Array.isArray(caps) && caps.includes(name)
    })
    .catch(() => false)
    .then((yes) => {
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
