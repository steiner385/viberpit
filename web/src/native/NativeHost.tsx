import * as React from 'react'
import { useNavigate } from 'react-router-dom'
import { useConfig } from '@/api/hooks'
import { registerWebMethods } from './bridge'
import { hasNativeCapability } from './capabilities'
import ShareHost, { type ShareHostProps } from './ShareHost'
import { requestDeviceTokenHandshake, useDeviceTokenHandshake } from './useDeviceTokenHandshake'

export type NativeHostProps = Pick<ShareHostProps, 'onShareToNewSession'>

/**
 * Mounted once by the shell (lazily, only inside the Android app). Handles the
 * shell's web methods, and hosts the share sheet when the shell reports `"share"`
 * and the server serves it (`nativeApp.share`).
 */
export default function NativeHost({ onShareToNewSession }: NativeHostProps): React.ReactNode {
  useDeviceTokenHandshake()
  const navigate = useNavigate()
  const { data: config } = useConfig()
  const served = !!config?.nativeApp?.share
  const [shareCapable, setShareCapable] = React.useState(false)
  // The `shareReady` nudge carries no data; each one just asks ShareHost to pull.
  const [shareNudge, setShareNudge] = React.useState(0)

  React.useEffect(() => registerWebMethods((p) => { void navigate(p) }, {
    shareReady: () => setShareNudge((n) => n + 1),
    deviceTokenNeeded: requestDeviceTokenHandshake,
  }), [navigate])

  React.useEffect(() => {
    if (!served) return
    let live = true
    void hasNativeCapability('share').then((yes) => { if (live) setShareCapable(yes) })
    return () => { live = false }
  }, [served])

  return served && shareCapable ? <ShareHost nudge={shareNudge} onShareToNewSession={onShareToNewSession} /> : null
}
