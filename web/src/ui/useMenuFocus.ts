// Menu focus management for the hand-built `role="menu"` popups (the session ⋯
// menu, the transcript Export menu, a card's ⋯ / quick-reply menus) — what
// `role="menu"` promises (WAI-ARIA APG; SC 2.1.1, 4.1.2) and what `ui/Menu`
// already does for the anchored pickers:
//
//  · opening moves focus onto the first item (so keydown, which goes to
//    document.activeElement, reaches the menu — clicking a <button> does not
//    focus it on macOS Safari / Firefox);
//  · ↑/↓ wrap through the items, Home/End jump to the ends;
//  · Escape closes and hands focus back to the trigger.
//
// One implementation, three consumers — a fourth hand-rolled copy is the
// parallel-implementation anti-pattern (#3670, siblings of #1416's fix).
import { useCallback, useEffect, useRef, type KeyboardEvent, type RefObject } from 'react'

/** The items a keyboard can land on: enabled, and not folded away (`hidden narrow:flex`). */
function menuItemsIn(menu: HTMLElement | null): HTMLElement[] {
  return [...(menu?.querySelectorAll<HTMLElement>('[role="menuitem"]') ?? [])]
    .filter((el) => !(el as HTMLButtonElement).disabled && getComputedStyle(el).display !== 'none')
}

export interface MenuFocus {
  /** Attach to the `role="menu"` element. */
  menuRef: RefObject<HTMLDivElement | null>
  /** `onKeyDown` for the `role="menu"` element: arrows, Home, End. */
  onMenuKeyDown: (e: KeyboardEvent) => void
  /** `onKeyDown` for a container holding trigger AND menu: Escape closes + refocuses the trigger. */
  onContainerKeyDown: (e: KeyboardEvent) => void
}

export function useMenuFocus(
  open: boolean,
  close: () => void,
  triggerRef: RefObject<HTMLElement | null>,
): MenuFocus {
  const menuRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (open) menuItemsIn(menuRef.current)[0]?.focus()
  }, [open])

  const onMenuKeyDown = useCallback((e: KeyboardEvent) => {
    const items = menuItemsIn(menuRef.current)
    if (items.length === 0) return
    const at = items.indexOf(document.activeElement as HTMLElement)
    const to = e.key === 'ArrowDown' ? (at + 1) % items.length
      : e.key === 'ArrowUp' ? (at - 1 + items.length) % items.length
      : e.key === 'Home' ? 0
      : e.key === 'End' ? items.length - 1
      : null
    if (to === null) return
    e.preventDefault()
    items[to].focus()
  }, [])

  // stopPropagation: dismissing a menu must not also trigger the shell's Esc
  // (detach from the session).
  const onContainerKeyDown = useCallback((e: KeyboardEvent) => {
    if (open && e.key === 'Escape') {
      e.stopPropagation()
      close()
      triggerRef.current?.focus()
    }
  }, [open, close, triggerRef])

  return { menuRef, onMenuKeyDown, onContainerKeyDown }
}
