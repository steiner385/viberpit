/**
 * The only native code in the main bundle: is this page inside the Android
 * app? Everything else under `native/` is lazy-loaded behind this check so web
 * users never download it.
 */
export function inNativeApp(): boolean {
  return typeof window !== 'undefined' && window.ViberPitAndroid !== undefined
}
