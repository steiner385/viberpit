/**
 * AndroidAppCard — a QR code that adds this server in the ViberPit Android app
 * (Plan 4 Task 8). It encodes `connectLink(origin)`; the phone's own camera
 * opens the app with it and the app asks before saving anything. The plain
 * origin is shown too, for typing it in.
 *
 * Lazy-loaded from DisplayLinksSection (its own chunk, with `uqr`), and never
 * inside the app itself.
 *
 * Copy uses the Clipboard API like the display-link Copy beside it, not `lib/copyText`:
 * that helper lives in the entry chunk, and importing it from here split it into a
 * preloaded chunk of its own (initialJs 300.8 → 301.0 kB gzip). Where the API is
 * missing (an insecure http:// tailnet address) the origin is still selectable text.
 *
 * `uqr` 0.1.3: latest stable on npm, checked 2026-12-03 (zero dependencies, MIT, unjs).
 */
import { useMemo, useState } from 'react'
import { encode } from 'uqr'
import { inNativeApp } from '@/native/present'
import { Button } from '@/ui/Button'
import { appAccepts, connectLink, isLoopbackHost } from './connectLink'

/** One `M x y h1v1h-1z` square per dark module, on a white quiet zone. */
function QrCode({ text, label }: { text: string; label: string }) {
  const { size, path } = useMemo(() => {
    const qr = encode(text, { ecc: 'M', border: 4 })
    let d = ''
    qr.data.forEach((row, y) => row.forEach((dark, x) => { if (dark) d += `M${x} ${y}h1v1h-1z` }))
    return { size: qr.size, path: d }
  }, [text])
  // Black on white in every theme: phone cameras read a light-on-dark code poorly.
  return (
    <svg role="img" aria-label={label} data-link={text} viewBox={`0 0 ${size} ${size}`}
         shapeRendering="crispEdges" className="size-48 shrink-0 rounded-md">
      <rect width={size} height={size} fill="#fff" />
      <path d={path} fill="#000" />
    </svg>
  )
}

export function AndroidAppCard({ origin = window.location.origin }: { origin?: string }) {
  const [copied, setCopied] = useState(false)
  if (inNativeApp()) return null
  const hostname = new URL(origin).hostname

  return (
    <div className="space-y-2" data-testid="android-app-card">
      <h3 className="text-sm font-medium text-ink">Android app</h3>
      {isLoopbackHost(hostname) ? (
        <p className="text-sm text-ink-muted">
          Open Settings from the address your phone uses (your tailnet or public URL) to get a code.
        </p>
      ) : !appAccepts(origin) ? (
        <p className="text-sm text-ink-muted">
          The ViberPit app can&apos;t use this address: it needs https://, or http:// to a Tailscale IP
          (100.64.0.0/10). Open Settings from such an address to get a code.
        </p>
      ) : (
        <div className="flex flex-wrap items-center gap-4">
          <QrCode text={connectLink(origin)} label={`QR code for ${origin}`} />
          <div className="min-w-48 flex-1 space-y-2">
            <p className="text-sm text-ink">
              Scan with your phone&apos;s camera to add this server in the ViberPit Android app.
            </p>
            <div className="flex items-center gap-2">
              <code className="select-all break-all text-sm text-ink">{origin}</code>
              {navigator.clipboard && (
                <Button type="button" size="sm" variant="secondary"
                        onClick={() => { void navigator.clipboard.writeText(origin).then(() => setCopied(true)) }}>
                  {copied ? 'Copied' : 'Copy'}
                </Button>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  )
}

export default AndroidAppCard
