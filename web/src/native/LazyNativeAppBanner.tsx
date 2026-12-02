import * as React from 'react'
import { inNativeApp } from './present'
import { lazyOrNull } from './lazyOrNull'

const Banner = lazyOrNull(() =>
  import('./NativeAppBanner').then((m) => ({ default: m.NativeAppBanner })))

/** The banner's entry point for the shell: loads its code only inside the Android app. */
export function LazyNativeAppBanner() {
  if (!inNativeApp()) return null
  return <React.Suspense fallback={null}><Banner /></React.Suspense>
}
