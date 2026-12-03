import { useEffect, useState } from 'react'
import { enablePush, disablePush, pushSupported, installState } from '@/api/push'
import { BRAND_NAME } from '@/brand'
import { inNativeApp } from '@/native/present'
import { LazyVoiceModeButton } from '@/native/LazyVoiceControls'

export function NotificationsToggle() {
  return (
    <div className="space-y-3">
      <PushToggle />
      {/* Android app only, when it reports "voice". */}
      <LazyVoiceModeButton />
    </div>
  )
}

function PushToggle() {
  const [state, setState] = useState<'idle' | 'subscribed' | 'denied'>('idle')
  const [busy, setBusy] = useState(false)
  const [managedByApp, setManagedByApp] = useState(false)
  // In the app, hold a neutral state until the capability check settles.
  const [checking, setChecking] = useState(inNativeApp)

  // Inside the Android app the shell owns notifications. The bridge is lazy-loaded
  // only there; a plain browser never downloads it.
  useEffect(() => {
    if (!inNativeApp()) return
    let live = true
    void (async () => {
      try {
        const { getNativeBridge } = await import('@/native/bridge')
        const caps = JSON.parse((await getNativeBridge()?.capabilities()) ?? '[]') as unknown
        if (live && Array.isArray(caps) && caps.includes('notifications')) setManagedByApp(true)
      } catch {
        // No answer from the shell: fall back to the Web Push toggle.
      } finally {
        if (live) setChecking(false)
      }
    })()
    return () => { live = false }
  }, [])

  if (checking) return <p className="text-sm text-ink-muted">Checking notification settings…</p>

  if (managedByApp) {
    return <p className="text-sm text-ink-muted">Notifications are managed by the Android app.</p>
  }

  if (installState() === 'needs-install') {
    return (
      <div className="text-sm text-ink-muted space-y-1">
        <p>
          iPhone and iPad deliver notifications only to an installed app, not to a Safari tab.
        </p>
        <ol className="list-decimal ml-4 space-y-0.5">
          <li>Tap Share, then <span className="font-medium">Add to Home Screen</span>.</li>
          <li>Open {BRAND_NAME} from your Home Screen.</li>
          <li>Come back to this setting and tap Enable.</li>
        </ol>
        <p className="text-xs">
          The order matters — enabling here in Safari does not carry over to the installed app.
        </p>
      </div>
    )
  }

  if (!pushSupported()) {
    return (
      <p className="text-sm text-ink-muted">
        Push notifications are not supported in this browser (needs HTTPS + a modern browser).
      </p>
    )
  }

  async function onEnable() {
    setBusy(true)
    try {
      const r = await enablePush()
      setState(r === 'subscribed' ? 'subscribed' : r === 'denied' ? 'denied' : 'idle')
    } finally {
      setBusy(false)
    }
  }

  async function onDisable() {
    setBusy(true)
    try {
      await disablePush()
      setState('idle')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="flex items-center justify-between gap-3">
      <div>
        <div className="text-sm font-medium">Phone notifications</div>
        {state === 'denied' && (
          <div className="text-xs text-danger">Permission denied — enable it in browser settings.</div>
        )}
        {state === 'subscribed' && (
          <div className="text-xs text-ink-muted">This device will receive alerts.</div>
        )}
      </div>
      {state === 'subscribed' ? (
        <button disabled={busy} onClick={onDisable} className="text-sm underline">
          Disable
        </button>
      ) : (
        <button disabled={busy} onClick={onEnable} className="text-sm underline">
          Enable
        </button>
      )}
    </div>
  )
}
