package com.viberpit.android.bridge

/**
 * Native constants of the web↔native bridge. `android/bridge-contract.json` is the source of truth
 * for method names, arities and [VERSION]; `BridgeContractTest` fails if this side drifts from it.
 */
object BridgeContract {
    /** Must equal the contract `version` (and the web's `WEB_BRIDGE_VERSION`). */
    const val VERSION = 1

    /** `window.ViberPitAndroid` — the name the web reads in `web/src/native/bridge.ts`. */
    const val NATIVE_OBJECT = "ViberPitAndroid"

    /** Native features this shell can back. Later plans append "notifications", "voice", "share". */
    val CAPABILITIES: List<String> = emptyList()
}
