import type { Virtualizer } from '@tanstack/react-virtual'

/**
 * Which row resizes `TranscriptView`'s virtualizer compensates with a scroll, so
 * the content the reader is looking at stays put. A predicate for
 * `Virtualizer.shouldAdjustScrollPositionOnItemSizeChange`; only consulted while
 * the view is NOT following the bottom — while pinned, the bottom is the
 * invariant and `useStickToBottom` re-pins after every growth.
 */
export type AnchorRule = NonNullable<Virtualizer<HTMLDivElement, Element>['shouldAdjustScrollPositionOnItemSizeChange']>

/**
 * The resting rule, as chat apps behave: a reader scrolled up stays on what they
 * are reading while content changes around it.
 *
 * Only a row that ends at or above the viewport top is compensated. virtual-core's
 * default compensates every row that merely STARTS above it — which includes the
 * streaming reply the reader has scrolled up into: each token's growth at its
 * bottom was "compensated" by scrolling down, so the text being read slid up off
 * the screen exactly as if the view were still following. A row straddling the
 * top edge grows below the reader; leaving the scroll alone is what keeps its
 * visible part still.
 *
 * Kept from the default: a re-measure of a row above is not compensated while the
 * user scrolls up (that fights their gesture: the "rows jump while scrolling up"
 * cascade), but a first measurement always is — it replaces an estimate.
 */
export const keepReadingAnchored: AnchorRule = (item, _delta, instance) =>
  item.end <= (instance.scrollOffset ?? 0)
  && (!instance.itemSizeCache.has(item.key) || instance.scrollDirection !== 'backward')

/**
 * While a prompt jump holds the view: compensate EVERY resize of a row above
 * the viewport. The resting rule skips a re-measured row's delta while the
 * scroll direction is backward — right for a user scrolling up, wrong for a jump
 * up, where a reply that settles shorter after the jump would drag the prompt off
 * the top. The jumped-to row itself sits at the top, so it is never compensated.
 */
export const holdJumpedRow: AnchorRule = (item, _delta, instance) => item.start < (instance.scrollOffset ?? 0)
