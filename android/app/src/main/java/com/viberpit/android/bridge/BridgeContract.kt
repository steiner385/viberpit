package com.viberpit.android.bridge

/**
 * Native constants of the web↔native bridge. `android/bridge-contract.json` is the source of truth
 * for method names, arities, [VERSION] and [TRANSPORT]; `BridgeContractTest` fails on drift.
 */
object BridgeContract {
    /** Must equal the contract `version` (and the web's `WEB_BRIDGE_VERSION`). */
    const val VERSION = 1

    /** Must equal the contract `transport`: `WebViewCompat.addWebMessageListener`, origin-scoped by Chromium. */
    const val TRANSPORT = "webMessageListener"

    /** `window.ViberPitAndroid` — the object the web reads in `web/src/native/bridge.ts`. */
    const val NATIVE_OBJECT = "ViberPitAndroid"

    /** Native features this shell can back. Later plans append "notifications", "voice", "share". */
    val CAPABILITIES: List<String> = emptyList()
}
