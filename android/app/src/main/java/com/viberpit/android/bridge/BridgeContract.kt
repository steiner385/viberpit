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
     * so the phone, not the browser, delivers its notifications.
     */
    const val CAPABILITY_NOTIFICATIONS = "notifications"

    /**
     * `capabilities()` value: the active server serves the device watch (`nativeApp.voiceWatch`), so
     * the web may call `startVoice`/`stopVoice`/`followSession`/`unfollowSession`.
     */
    const val CAPABILITY_VOICE = "voice"

    /**
     * `capabilities()` value: this host has a share inbox, so the web may call
     * `pendingShare`/`readShareChunk`/`finishShare` (when the server reports `nativeApp.share`).
     */
    const val CAPABILITY_SHARE = "share"

    /** Contract web method: a nudge with no data that a share is waiting; the web pulls it. */
    const val WEB_SHARE_READY = "shareReady"

    /**
     * Contract web method: a nudge with no data that this shell has no device token for the page's
     * server (a background 401 cleared it); the web re-runs its handshake without a reload.
     */
    const val WEB_DEVICE_TOKEN_NEEDED = "deviceTokenNeeded"
}
