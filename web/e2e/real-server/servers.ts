/**
 * One real edge per spec group, each with its own SQLite file. Isolation matters:
 * the passkey-login rate limiter is per peer address, and every browser here is
 * 127.0.0.1, so two groups sharing an edge would spend one bucket.
 *
 * WebAuthn refuses an IP-address RP ID, so origins are `localhost`, not 127.0.0.1.
 */
export const EDGES = {
  lifecycle: 'http://localhost:8799',
  negatives: 'http://localhost:8800',
} as const
