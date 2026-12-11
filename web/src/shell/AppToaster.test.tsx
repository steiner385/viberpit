import { describe, it, expect, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { stubMatchMedia } from '@/test/matchMedia'
import { AppToaster } from './AppToaster'
import { TOAST_INSET_VARS } from './toastInsets'

// Capture the props handed to sonner instead of rendering its DOM: the
// contract under test is the configuration, not sonner's internals.
vi.mock('sonner', () => ({
  Toaster: (props: Record<string, unknown>) => (
    <div data-testid="toaster" data-props={JSON.stringify(props)} />
  ),
}))

function toasterProps(): Record<string, unknown> {
  render(<AppToaster />)
  return JSON.parse(screen.getByTestId('toaster').dataset.props ?? '{}')
}

type Offset = Record<'top' | 'left' | 'right' | 'bottom', string | undefined>

const PHONE = '(max-width: 600px)'

describe('AppToaster — placement', () => {
  it('desktop: bottom-left of the content band, above the dock, at most three pills', () => {
    stubMatchMedia([])
    const props = toasterProps()
    const offset = props.offset as Offset
    expect(props.position).toBe('bottom-left')
    expect(offset.left).toContain(`var(${TOAST_INSET_VARS.left}`)
    expect(offset.bottom).toContain(`var(${TOAST_INSET_VARS.bottom}`)
    expect(props.visibleToasts).toBe(3)
    expect(props.expand).toBe(false)
  })

  it('phone: a strip at the top of the band', () => {
    stubMatchMedia([PHONE])
    const props = toasterProps()
    const mobile = props.mobileOffset as Offset
    expect(props.position).toBe('top-center')
    expect(mobile.top).toContain(`var(${TOAST_INSET_VARS.top}`)
    expect(mobile.left).toContain(`var(${TOAST_INSET_VARS.left}`)
    expect(mobile.right).toContain(`var(${TOAST_INSET_VARS.right}`)
  })

  it('falls back to the safe-area viewport edge when the shell (and its insets) are gone', () => {
    stubMatchMedia([])
    expect((toasterProps().offset as Offset).bottom).toMatch(/max\(.*env\(safe-area-inset-bottom/)
    cleanup()
    stubMatchMedia([PHONE])
    expect((toasterProps().mobileOffset as Offset).top).toMatch(/max\(.*env\(safe-area-inset-top/)
  })

  it('offers a close button so a toast never has to be waited out', () => {
    expect(toasterProps().closeButton).toBe(true)
  })
})

describe('AppToaster — the single mount', () => {
  const here = dirname(fileURLToPath(import.meta.url)) // .../web/src/shell
  const main = readFileSync(join(here, '..', 'main.tsx'), 'utf8')

  it('main.tsx mounts AppToaster after (outside) the ErrorBoundary', () => {
    const boundaryClose = main.indexOf('</ErrorBoundary>')
    const mount = main.indexOf('<AppToaster />')
    expect(boundaryClose).toBeGreaterThan(-1)
    expect(mount).toBeGreaterThan(boundaryClose)
  })

  it('main.tsx does not also import sonner itself (one Toaster, configured here)', () => {
    expect(main).not.toMatch(/from ['"]sonner['"]/)
  })
})
