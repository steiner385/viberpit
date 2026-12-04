/**
 * Shared harness for the virtual screen-reader suites (#1416).
 *
 * `@guidepup/virtual-screen-reader` builds an accessibility tree from the DOM
 * (ACCNAME / HTML-AAM / WAI-ARIA) and "speaks" it: cursor moves, focus changes
 * and live-region mutations all append to one spoken-phrase log. These suites
 * assert on that log — what a screen-reader user would hear — rather than on
 * DOM shape.
 *
 * What it is NOT: NVDA, VoiceOver or TalkBack. It models the accessibility
 * tree a spec-following AT would see; it does not model a browser's own
 * accessibility-tree heuristics, an AT's verbosity settings, speech queueing or
 * interruption, or the known divergences between real AT/browser pairs (e.g.
 * whether a role=status inserted with its content already present is read).
 * The manual protocol in docs/audits/wcag-2.2-aa-conformance.md §3 still owns
 * those.
 */
import { virtual } from '@guidepup/virtual-screen-reader'
import { act } from '@testing-library/react'

export { virtual }

/** Start the reader over the whole document — dialogs, menus and toasts portal
 *  outside the render container, so a container-scoped reader would miss them. */
export async function startReader(): Promise<void> {
  await virtual.start({ container: document.body })
}

/** Let React commit and the reader's MutationObserver drain. Live-region and
 *  focus announcements are produced asynchronously off DOM mutations/events. */
export async function settle(): Promise<void> {
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0))
  })
  await new Promise((r) => setTimeout(r, 0))
}

/** Everything the reader has said so far. */
export async function heard(): Promise<string[]> {
  return virtual.spokenPhraseLog()
}

/** Only the live-region announcements (`polite: …` / `assertive: …`). */
export async function announcements(): Promise<string[]> {
  return (await heard()).filter((p) => /^(polite|assertive): /.test(p))
}

/** Clear the log so a test can assert on what is said from here on. */
export async function resetLog(): Promise<void> {
  await virtual.clearSpokenPhraseLog()
  await virtual.clearItemTextLog()
}

/**
 * Jump with `command` until the reader wraps back to a node it already visited,
 * returning the phrase spoken at each distinct stop. The reader's quick-nav
 * commands wrap at the end of the document, so "seen this node" — not "same
 * phrase" (two headings can share a name) — is the stop condition.
 */
async function quickNavPass(command: (typeof virtual.commands)[keyof typeof virtual.commands], limit = 100) {
  const seen = new Set<Node>()
  const out: string[] = []
  for (let i = 0; i < limit; i++) {
    await virtual.perform(command)
    const node = virtual.activeNode
    if (!node || seen.has(node)) break
    seen.add(node)
    out.push(await virtual.lastSpokenPhrase())
  }
  return out
}

/** The user's "list the headings" pass (H in NVDA browse mode, the VO rotor). */
export function headingsByNavigation(): Promise<string[]> {
  return quickNavPass(virtual.commands.moveToNextHeading)
}

/** The same pass over landmarks (D in NVDA browse mode). */
export function landmarksByNavigation(): Promise<string[]> {
  return quickNavPass(virtual.commands.moveToNextLandmark)
}

/** Arrow through the element the cursor is on until `end of …` for it is spoken. */
export async function readThrough(endPrefix: string, limit = 200): Promise<void> {
  for (let i = 0; i < limit; i++) {
    if ((await virtual.lastSpokenPhrase()).startsWith(endPrefix)) return
    await virtual.next()
  }
  throw new Error(`readThrough: never heard "${endPrefix}"`)
}
