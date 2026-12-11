import { describe, expect, it } from 'vitest'
import type { VirtualItem } from '@tanstack/react-virtual'
import { holdJumpedRow, keepReadingAnchored, type AnchorRule } from './anchorRules'

type Instance = Parameters<AnchorRule>[2]

function instance(scrollOffset: number, opts: { measured?: string[]; direction?: 'forward' | 'backward' | null } = {}): Instance {
  return {
    scrollOffset,
    scrollDirection: opts.direction ?? null,
    itemSizeCache: new Map((opts.measured ?? []).map((k) => [k, 1])),
  } as unknown as Instance
}

function row(key: string, start: number, size: number): VirtualItem {
  return { key, index: 0, start, size, end: start + size, lane: 0 }
}

describe('keepReadingAnchored', () => {
  it('leaves the scroll alone when the streaming reply the reader scrolled into grows', () => {
    // The reply starts above the viewport top (1000) and runs past it: its growth
    // lands below what the reader sees, so compensating would slide the text away.
    expect(keepReadingAnchored(row('t9', 800, 600), 40, instance(1000, { measured: ['t9'] }))).toBe(false)
  })

  it('leaves rows below the viewport top alone', () => {
    expect(keepReadingAnchored(row('t10', 1200, 100), 40, instance(1000, { measured: ['t10'] }))).toBe(false)
  })

  it('compensates a row wholly above the viewport, so what the reader sees stays put', () => {
    expect(keepReadingAnchored(row('t3', 200, 300), 40, instance(1000, { measured: ['t3'] }))).toBe(true)
    expect(keepReadingAnchored(row('t3', 700, 300), 40, instance(1000, { measured: ['t3'] }))).toBe(true)
  })

  it('does not fight a user scrolling up with a re-measure, but always replaces a first estimate', () => {
    const above = row('t3', 200, 300)
    expect(keepReadingAnchored(above, 40, instance(1000, { measured: ['t3'], direction: 'backward' }))).toBe(false)
    expect(keepReadingAnchored(above, 40, instance(1000, { direction: 'backward' }))).toBe(true)
  })
})

describe('holdJumpedRow', () => {
  it('compensates every row starting above the top, but not the jumped-to row at the top', () => {
    expect(holdJumpedRow(row('t3', 200, 300), 40, instance(1000, { measured: ['t3'], direction: 'backward' }))).toBe(true)
    expect(holdJumpedRow(row('t4', 1000, 300), 40, instance(1000))).toBe(false)
  })
})
