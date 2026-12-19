/**
 * Does this element belong to something the user is typing into?
 *
 * Window-level key maps (the Triage Inbox) guard on the event TARGET with it, so
 * `a`/`r`/`x` never fire mid-word; the session cards ask it of
 * `document.activeElement` before moving focus (`focusWouldInterruptTyping`).
 *
 * NOT the whole guard: a button is not a typing target, and a modal sheet's
 * first focused child is its Close button — see `overlayIsOpen()`
 * (`shell/useOverlayState`), which `InboxScopeBody` checks first.
 */
export function isTypingTarget(target: EventTarget | null): boolean {
  const el = target as (HTMLElement & { isContentEditable?: boolean }) | null
  if (!el || typeof el.tagName !== 'string') return false
  if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT') return true
  if (el.isContentEditable) return true
  return typeof el.closest === 'function' && el.closest('[contenteditable="true"]') !== null
}

/**
 * Would focusing something in `card` now take focus from someone mid-answer?
 *
 * True when focus sits in a text field that holds text (the composer mid-sentence),
 * or in any text field of the same ask panel (the card's own reply box). An EMPTY
 * field elsewhere is not typing: a card arriving then still takes focus, so a
 * keyboard user lands on its options.
 *
 * The cards auto-focus their first option on mount, and Space on that option answers
 * the card. Without this guard a card that appeared — or re-mounted — mid-sentence
 * turned the user's next Space into an answer they never chose.
 */
export function focusWouldInterruptTyping(card: Element | null): boolean {
  if (typeof document === 'undefined') return false
  const active = document.activeElement
  if (!isTypingTarget(active) || active === card) return false
  const scope = card?.closest('[role="region"]') ?? card?.closest('[role="group"]')
  if (scope?.contains(active)) return true
  const value = (active as HTMLInputElement).value
  return typeof value === 'string' ? value !== '' : (active?.textContent ?? '') !== ''
}
