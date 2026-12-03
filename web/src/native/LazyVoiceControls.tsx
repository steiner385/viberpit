import * as React from 'react'
import { inNativeApp } from './present'
import { lazyOrNull } from './lazyOrNull'
import type { FollowSessionItemProps } from './VoiceControls'

const FollowItem = lazyOrNull<FollowSessionItemProps>(() =>
  import('./VoiceControls').then((m) => ({ default: m.FollowSessionItem })))

const VoiceButton = lazyOrNull(() =>
  import('./VoiceControls').then((m) => ({ default: m.VoiceModeButton })))

/** The session menu's follow item: loads its code only inside the Android app. */
export function LazyFollowSessionItem(props: FollowSessionItemProps) {
  if (!inNativeApp()) return null
  return <React.Suspense fallback={null}><FollowItem {...props} /></React.Suspense>
}

/** Settings' Voice mode button: loads its code only inside the Android app. */
export function LazyVoiceModeButton() {
  if (!inNativeApp()) return null
  return <React.Suspense fallback={null}><VoiceButton /></React.Suspense>
}
