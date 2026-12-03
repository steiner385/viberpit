/**
 * The add-server link the Android app opens (Plan 4 Task 8). The app treats
 * every part of it as untrusted (`ConnectLink.parse`: exactly one `server`
 * parameter, normalized and probed, then confirmed by the user).
 */
export function connectLink(origin: string): string {
  return `viberpit://connect?server=${encodeURIComponent(origin)}`
}

/** `localhost`, `127.0.0.0/8` or `::1` (bracketed or not): an address no phone can reach. */
export function isLoopbackHost(hostname: string): boolean {
  const host = hostname.toLowerCase()
  if (host === 'localhost' || host === '::1' || host === '[::1]') return true
  const octets = host.split('.')
  return octets.length === 4 && octets[0] === '127' && octets.every((o) => /^\d{1,3}$/.test(o) && Number(o) <= 255)
}

/**
 * Whether the app's `ServerUrl.normalize` (release build) takes this origin: https://, or http://
 * only to a Tailscale IPv4 address (100.64.0.0/10, strict dotted quad). A mirror of the Kotlin
 * rule, not a second policy — the app re-checks every link; this only avoids printing a code it
 * would refuse.
 */
export function appAccepts(origin: string): boolean {
  let url: URL
  try {
    url = new URL(origin)
  } catch {
    return false
  }
  if (url.protocol === 'https:') return true
  if (url.protocol !== 'http:') return false
  const octets = url.hostname.split('.')
  if (octets.length !== 4 || !octets.every((o) => /^(0|[1-9]\d{0,2})$/.test(o) && Number(o) <= 255)) return false
  return Number(octets[0]) === 100 && Number(octets[1]) >= 64 && Number(octets[1]) <= 127
}
