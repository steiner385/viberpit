import { useRef } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { useStickToBottom } from './useStickToBottom'
import { ScrollToBottomButton } from './ScrollToBottomButton'

// A ResizeObserver whose callback the test fires by hand — jsdom has no layout,
// so "content grew" is modelled as: bump scrollHeight, then fire the observer.
let fireResize: () => void = () => {}
let observed: Element[] = []
class ControlledResizeObserver {
  constructor(cb: () => void) { fireResize = cb }
  observe(el: Element) { observed.push(el) }
  disconnect() {}
  unobserve() {}
}

function Harness({ followSignal }: { followSignal?: unknown }) {
  const scrollRef = useRef<HTMLDivElement>(null)
  const contentRef = useRef<HTMLDivElement>(null)
  const s = useStickToBottom({ scrollRef, contentRef, followSignal })
  return (
    <div style={{ position: 'relative' }}>
      <div ref={scrollRef} data-testid="scroller" onScroll={s.handleScroll}>
        <div ref={contentRef} />
      </div>
      {s.showScrollButton && <ScrollToBottomButton onClick={() => s.scrollToBottom({ smooth: true })} />}
    </div>
  )
}

/** Mutable geometry: `height` of content in a `view`-px (400) viewport, starting at the bottom. */
function geometry(el: HTMLElement, height = 1000) {
  const g = { height, view: 400, top: height - 400, smoothCalls: 0 }
  Object.defineProperty(el, 'scrollHeight', { get: () => g.height, configurable: true })
  Object.defineProperty(el, 'clientHeight', { get: () => g.view, configurable: true })
  // Clamped like a browser: setting scrollTop = scrollHeight lands at height - view.
  Object.defineProperty(el, 'scrollTop', {
    get: () => g.top,
    set: (v: number) => { g.top = Math.max(0, Math.min(v, g.height - g.view)) },
    configurable: true,
  })
  // Model a smooth scroll as "started, not yet arrived": record it, move nowhere.
  el.scrollTo = ((o: ScrollToOptions) => {
    if (o.behavior === 'smooth') { g.smoothCalls += 1; return }
    el.scrollTop = o.top ?? 0
  }) as typeof el.scrollTo
  return g
}

/** The programmatic-scroll guard clears on the next frame; a user scroll lands later. */
const nextFrame = () => act(() => new Promise<void>((r) => requestAnimationFrame(() => r())))

function userScrollTo(el: HTMLElement, top: number) {
  el.scrollTop = top
  fireEvent.scroll(el)
}

function grow(g: { height: number }, by: number) {
  g.height += by
  act(() => fireResize())
}

const button = () => screen.queryByRole('button', { name: 'Scroll to bottom' })

function setReducedMotion(reduce: boolean) {
  vi.stubGlobal('matchMedia', (q: string) => ({ matches: reduce && q.includes('reduce'), media: q }))
}

beforeEach(() => {
  observed = []
  vi.stubGlobal('ResizeObserver', ControlledResizeObserver)
  setReducedMotion(false)
})
afterEach(() => { vi.unstubAllGlobals() })

describe('useStickToBottom', () => {
  it('follows growing content down while the user is at the bottom', async () => {
    render(<Harness />)
    const el = screen.getByTestId('scroller')
    const g = geometry(el)
    grow(g, 500) // a streamed reply, an expanded tool card, a late-loading image…
    expect(el.scrollTop).toBe(1100)
    // The pin's own scroll event, delivered after yet more growth, must not unstick.
    g.height += 300
    fireEvent.scroll(el)
    await nextFrame()
    grow(g, 0)
    expect(el.scrollTop).toBe(1400)
    expect(button()).toBeNull()
  })

  it('treats a scroll within the threshold of the bottom as still at the bottom', async () => {
    render(<Harness />)
    const el = screen.getByTestId('scroller')
    const g = geometry(el)
    await nextFrame()
    userScrollTo(el, 550) // 50px above the bottom
    expect(button()).toBeNull()
    grow(g, 200)
    expect(el.scrollTop).toBe(800)
  })

  it('stops following and shows the button once the user scrolls up', async () => {
    render(<Harness />)
    const el = screen.getByTestId('scroller')
    const g = geometry(el)
    await nextFrame()
    userScrollTo(el, 200)
    expect(button()).toBeInTheDocument()
    grow(g, 500)
    expect(el.scrollTop).toBe(200) // reading history is left alone
  })

  it('the button jumps to the bottom and re-enables following', async () => {
    setReducedMotion(true) // instant jump, so the position is checkable immediately
    render(<Harness />)
    const el = screen.getByTestId('scroller')
    const g = geometry(el)
    await nextFrame()
    userScrollTo(el, 200)
    fireEvent.click(button()!)
    expect(el.scrollTop).toBe(600)
    expect(button()).toBeNull()
    grow(g, 300)
    expect(el.scrollTop).toBe(900)
  })

  it('animates the button jump unless reduced motion is on, without unsticking mid-flight', async () => {
    render(<Harness />)
    const el = screen.getByTestId('scroller')
    const g = geometry(el)
    await nextFrame()
    userScrollTo(el, 200)
    fireEvent.click(button()!)
    expect(g.smoothCalls).toBe(1)
    // The animation's intermediate positions are above the bottom by construction.
    userScrollTo(el, 400)
    expect(button()).toBeNull()
    grow(g, 300) // content landing mid-animation is still followed
    expect(el.scrollTop).toBe(900)
  })

  it('a user gesture during the smooth jump hands control back to the user', async () => {
    render(<Harness />)
    const el = screen.getByTestId('scroller')
    geometry(el)
    await nextFrame()
    userScrollTo(el, 200)
    fireEvent.click(button()!)
    fireEvent.wheel(el)
    userScrollTo(el, 150)
    expect(button()).toBeInTheDocument()
  })

  it('an upward wheel unsticks even when it lands in the same frame as a pin', () => {
    render(<Harness />)
    const el = screen.getByTestId('scroller')
    const g = geometry(el)
    // Content grows → the pin flags this frame's scroll events as its own…
    grow(g, 500)
    // …and the reader flicks up within that same frame. Its scroll event is
    // swallowed by the guard; the wheel itself must still count as leaving.
    fireEvent.wheel(el, { deltaY: -400 })
    userScrollTo(el, 200)
    expect(button()).toBeInTheDocument()
    grow(g, 300) // the next remeasure must not drag them back down
    expect(el.scrollTop).toBe(200)
  })

  it('scroll events still near the bottom after an upward wheel do not re-stick until the reader comes back', async () => {
    render(<Harness />)
    const el = screen.getByTestId('scroller')
    const g = geometry(el)
    await nextFrame()
    fireEvent.wheel(el, { deltaY: -400 })
    // A stale pin event, or the first frames of an animated wheel scroll, land
    // within the near-bottom threshold — they must not read as "back at the bottom".
    userScrollTo(el, 580)
    grow(g, 300)
    expect(el.scrollTop).toBe(580)
    expect(button()).toBeInTheDocument()
    // Once the reader has left the zone, coming back down re-sticks as usual.
    userScrollTo(el, 300)
    userScrollTo(el, 880)
    expect(button()).toBeNull()
    grow(g, 100)
    expect(el.scrollTop).toBe(1000)
  })

  it('a downward wheel after an upward one hands re-sticking back to the scroll position', async () => {
    render(<Harness />)
    const el = screen.getByTestId('scroller')
    const g = geometry(el)
    await nextFrame()
    fireEvent.wheel(el, { deltaY: -40 })
    userScrollTo(el, 570)
    fireEvent.wheel(el, { deltaY: 40 })
    userScrollTo(el, 600)
    expect(button()).toBeNull()
    grow(g, 100)
    expect(el.scrollTop).toBe(700)
  })

  it('an upward wheel with nowhere to go up (a short transcript) keeps following', () => {
    render(<Harness />)
    const el = screen.getByTestId('scroller')
    const g = geometry(el, 300) // fits the 400px viewport…
    el.scrollTop = 0 // …so it rests at the top
    fireEvent.wheel(el, { deltaY: -400 })
    expect(button()).toBeNull()
    grow(g, 500)
    expect(el.scrollTop).toBe(400)
  })

  it('a downward wheel, or an upward one a nested scroller consumes, leaves the pin alone', () => {
    render(<Harness />)
    const el = screen.getByTestId('scroller')
    const g = geometry(el)
    fireEvent.wheel(el, { deltaY: 400 })
    const nested = document.createElement('pre')
    el.firstElementChild!.appendChild(nested)
    Object.defineProperty(nested, 'scrollHeight', { value: 500 })
    Object.defineProperty(nested, 'clientHeight', { value: 100 })
    nested.scrollTop = 50 // a code block scrolled partway: it takes the wheel
    fireEvent.wheel(nested, { deltaY: -400 })
    expect(button()).toBeNull()
    grow(g, 300)
    expect(el.scrollTop).toBe(900)
  })

  it('a send (followSignal change) re-sticks even when scrolled up; the initial value does not', async () => {
    const { rerender } = render(<Harness followSignal={0} />)
    const el = screen.getByTestId('scroller')
    const g = geometry(el)
    await nextFrame()
    userScrollTo(el, 200)
    rerender(<Harness followSignal={0} />)
    expect(el.scrollTop).toBe(200)
    rerender(<Harness followSignal={1} />)
    expect(el.scrollTop).toBe(600)
    expect(button()).toBeNull()
    grow(g, 400)
    expect(el.scrollTop).toBe(1000)
  })

  it('keeps the end in view when the viewport shrinks under it (a question panel, the composer growing)', async () => {
    render(<Harness />)
    const el = screen.getByTestId('scroller')
    const g = geometry(el)
    // The scroller itself is observed, not only the content: a panel mounting below
    // the transcript shrinks the viewport without the content changing size.
    expect(observed).toContain(el)
    await nextFrame()
    g.view = 250 // the answer buttons take 150px off the bottom
    act(() => fireResize())
    expect(el.scrollTop).toBe(750) // the last line sits right above the panel
    expect(button()).toBeNull()
  })

  it('a viewport shrink leaves a reader scrolled up where they are', async () => {
    render(<Harness />)
    const el = screen.getByTestId('scroller')
    const g = geometry(el)
    await nextFrame()
    userScrollTo(el, 200)
    g.view = 250
    act(() => fireResize())
    expect(el.scrollTop).toBe(200)
  })
})
