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
