import { describe, it, expect, afterEach } from 'vitest'
import { render } from '@testing-library/react'
import {
  computeToastInsets,
  flushToastInsets,
  registerToastAnchor,
  useToastAnchor,
  TOAST_INSET_VARS,
} from './toastInsets'

function rect(top: number, left: number, right: number, bottom: number): DOMRect {
  return { top, left, right, bottom, width: right - left, height: bottom - top, x: left, y: top, toJSON: () => ({}) }
}

function boxed(r: DOMRect): HTMLElement {
  const el = document.createElement('div')
  el.getBoundingClientRect = () => r
  document.body.appendChild(el)
  return el
}

function vars(): Record<'top' | 'left' | 'right' | 'bottom', string> {
  const s = document.documentElement.style
  return {
    top: s.getPropertyValue(TOAST_INSET_VARS.top),
    left: s.getPropertyValue(TOAST_INSET_VARS.left),
    right: s.getPropertyValue(TOAST_INSET_VARS.right),
    bottom: s.getPropertyValue(TOAST_INSET_VARS.bottom),
  }
}

describe('computeToastInsets', () => {
  const band = rect(0, 0, 1000, 800)

  it('is null without a band — the toaster falls back to the viewport', () => {
    expect(computeToastInsets(null, [], 1000, 800)).toBeNull()
  })

  it('bounds the toast by the band: its top, left and right edges, and its bottom when nothing is above it', () => {
    expect(computeToastInsets(rect(40, 64, 900, 700), [], 1000, 800)).toEqual({ top: 40, left: 64, right: 100, bottom: 100 })
  })

  it('bottom clears the dock when it overlaps the pill column', () => {
    expect(computeToastInsets(band, [rect(700, 0, 1000, 800)], 1000, 800)?.bottom).toBe(100)
  })

  it('a dock right of the pill column is ignored', () => {
    expect(computeToastInsets(band, [rect(700, 500, 1000, 800)], 1000, 800)?.bottom).toBe(0)
  })

  it('the highest overlapping bottom anchor wins', () => {
    const listFooter = rect(740, 0, 300, 800)
    const dock = rect(700, 300, 1000, 800)
    expect(computeToastInsets(band, [listFooter, dock], 1000, 800)?.bottom).toBe(100)
  })

  it('ignores a bottom anchor that is not laid out', () => {
    expect(computeToastInsets(band, [rect(0, 0, 0, 0)], 1000, 800)?.bottom).toBe(0)
  })

  it('never reports a negative inset', () => {
    expect(computeToastInsets(rect(-10, -5, 1200, 900), [], 1000, 800)).toEqual({ top: 0, left: 0, right: 0, bottom: 0 })
  })
})

describe('toast inset registry', () => {
  const cleanups: Array<() => void> = []
  afterEach(() => {
    cleanups.splice(0).forEach((c) => c())
    flushToastInsets()
    document.body.replaceChildren()
  })

  it('publishes the band as CSS variables on :root', () => {
    // jsdom's viewport is 1024px wide; keep the band inside it so `right` is real.
    cleanups.push(registerToastAnchor(boxed(rect(48, 72, 900, 700)), 'band'))
    flushToastInsets()
    expect(vars()).toEqual({
      top: '48px',
      left: '72px',
      right: `${window.innerWidth - 900}px`,
      bottom: `${window.innerHeight - 700}px`,
    })
  })

  it('raises the bottom past a registered bottom anchor, and lowers it again when the anchor leaves', () => {
    cleanups.push(registerToastAnchor(boxed(rect(0, 0, 800, window.innerHeight)), 'band'))
    const off = registerToastAnchor(boxed(rect(window.innerHeight - 90, 0, 800, window.innerHeight)), 'bottom')
    flushToastInsets()
    expect(vars().bottom).toBe('90px')
    off()
    flushToastInsets()
    expect(vars().bottom).toBe('0px')
  })

  it('clears the variables when the band unregisters, so a crashed shell leaves no stale inset', () => {
    const off = registerToastAnchor(boxed(rect(48, 0, 800, 700)), 'band')
    flushToastInsets()
    expect(vars().top).toBe('48px')
    off()
    flushToastInsets()
    expect(vars()).toEqual({ top: '', left: '', right: '', bottom: '' })
  })

  it('unregistering every anchor removes all four variables', () => {
    const offBand = registerToastAnchor(boxed(rect(48, 0, 800, 700)), 'band')
    const offDock = registerToastAnchor(boxed(rect(650, 0, 800, 700)), 'bottom')
    flushToastInsets()
    offDock()
    offBand()
    flushToastInsets()
    expect(vars()).toEqual({ top: '', left: '', right: '', bottom: '' })
  })

  it('useToastAnchor registers on mount and unregisters on unmount', () => {
    function Band() {
      const ref = useToastAnchor('band')
      return <div ref={(el) => { if (el) el.getBoundingClientRect = () => rect(30, 10, 500, 600); return ref(el) }} />
    }
    const view = render(<Band />)
    flushToastInsets()
    expect(vars().top).toBe('30px')
    view.unmount()
    flushToastInsets()
    expect(vars().top).toBe('')
  })
})
