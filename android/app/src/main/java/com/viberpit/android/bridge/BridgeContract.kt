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

    /**
     * `capabilities()` value: this server's push registration is [com.viberpit.android.push.PushState.Active],
     * so the phone, not the browser, delivers its notifications. Later plans add "share".
     */
    const val CAPABILITY_NOTIFICATIONS = "notifications"

    /**
     * `capabilities()` value: the active server serves the device watch (`nativeApp.voiceWatch`), so
     * the web may call `startVoice`/`stopVoice`/`followSession`/`unfollowSession`.
     */
    const val CAPABILITY_VOICE = "voice"
}
