/**
 * Device emulation shared by the e2e specs.
 *
 * Firefox does not implement `isMobile`. Older Playwright refused the option
 * outright; current Playwright takes it, but then `page.setViewportSize` never
 * returns, so a spec that sets the viewport times out on Firefox only (#3754).
 * On Firefox, `phone` therefore applies touch and the viewport without the
 * mobile viewport. That is all the layout needs, since it keys off viewport
 * width and pointer capability.
 */

/** Whether the engine can emulate a mobile viewport (`isMobile`). */
export const supportsIsMobile = (browserName: string): boolean => browserName !== 'firefox'

/** The fixture value for `isMobile`: on where the engine has it, off on Firefox. */
export const isMobileWhereSupported = async (
  { browserName }: { browserName: string },
  provide: (v: boolean) => Promise<void>,
): Promise<void> => {
  await provide(supportsIsMobile(browserName))
}

/** A phone with a coarse pointer, for `test.use()`: touch, plus a mobile viewport where the engine has one. */
export const phone = (viewport: { width: number; height: number }) => ({
  viewport,
  hasTouch: true,
  isMobile: isMobileWhereSupported,
})
