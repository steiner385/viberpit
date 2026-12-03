import * as React from 'react'

/**
 * `React.lazy` for the Android-only chunks: a failed chunk load (flaky mobile
 * network, or a deploy replacing hashed chunks) renders nothing and warns,
 * instead of throwing into the root error boundary and blanking the app.
 */
export function lazyOrNull(
  load: () => Promise<{ default: () => React.ReactNode }>,
): React.LazyExoticComponent<() => React.ReactNode>
/** With props: name them explicitly, `lazyOrNull<Props>(…)`. */
export function lazyOrNull<P extends object>(
  load: () => Promise<{ default: (props: P) => React.ReactNode }>,
): React.LazyExoticComponent<(props: P) => React.ReactNode>
export function lazyOrNull<P extends object>(
  load: () => Promise<{ default: (props: P) => React.ReactNode }>,
): React.LazyExoticComponent<(props: P) => React.ReactNode> {
  return React.lazy(() =>
    load().catch((err: unknown) => {
      console.warn('native chunk failed to load', err)
      return { default: () => null }
    }),
  )
}
