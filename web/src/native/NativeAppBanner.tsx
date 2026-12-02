import * as React from 'react'
import { Banner } from '@/ui/Banner'
import { useConfig } from '@/api/hooks'
import { getNativeBridge } from './bridge'

/** Shown inside the Android app when the server predates the native-app API. */
export function NativeAppBanner() {
  const { data: config } = useConfig()
  const [dismissed, setDismissed] = React.useState(false)
  if (dismissed || !config || config.nativeApp || !getNativeBridge()) return null
  return (
    <Banner tone="info" onDismiss={() => setDismissed(true)}>
      This server doesn&apos;t support the Android app&apos;s extra features yet. Update ViberPit on the
      server to enable notifications and voice.
    </Banner>
  )
}
