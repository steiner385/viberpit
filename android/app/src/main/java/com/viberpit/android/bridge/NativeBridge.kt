package com.viberpit.android.bridge

import android.webkit.JavascriptInterface
import com.viberpit.android.auth.DeviceToken
import com.viberpit.android.auth.DeviceTokenStore
import com.viberpit.android.web.NavigationPolicy
import kotlinx.coroutines.runBlocking
import org.json.JSONArray

/**
 * `window.ViberPitAndroid`. Methods run on the WebView's JavaBridge thread, not the UI thread.
 * Every method first asks [currentUrl] (the host reads it on the UI thread) and no-ops, returning
 * "", unless the page is on [serverOrigin]. Nothing here ever returns the token itself.
 */
class NativeBridge(
    private val serverOrigin: String,
    private val tokenStore: DeviceTokenStore,
    private val currentUrl: () -> String?,
) {
    @JavascriptInterface
    fun bridgeVersion(): String = ifOnOrigin { BridgeContract.VERSION.toString() }

    @JavascriptInterface
    fun capabilities(): String = ifOnOrigin { JSONArray(BridgeContract.CAPABILITIES).toString() }

    @JavascriptInterface
    fun storeDeviceToken(tokenId: String?, token: String?) {
        ifOnOrigin {
            if (isHeaderSafe(tokenId, MAX_ID) && isHeaderSafe(token, MAX_TOKEN)) {
                runBlocking { tokenStore.put(serverOrigin, DeviceToken(tokenId!!, token!!)) }
            }
            ""
        }
    }

    @JavascriptInterface
    fun hasDeviceToken(): String = ifOnOrigin {
        (runBlocking { tokenStore.get(serverOrigin) } != null).toString()
    }

    private inline fun ifOnOrigin(block: () -> String): String {
        val url = currentUrl() ?: return ""
        if (!NavigationPolicy.isSameOrigin(serverOrigin, url)) return ""
        // A Keystore/DataStore failure must not surface into page JS. "" (not "false") keeps the
        // web handshake from minting a fresh token on every load while storage is broken.
        return try {
            block()
        } catch (_: Exception) {
            ""
        }
    }

    private companion object {
        const val MAX_ID = 128
        const val MAX_TOKEN = 4096

        /** Non-empty printable ASCII without spaces: it ends up in an HTTP header. */
        fun isHeaderSafe(value: String?, max: Int): Boolean =
            !value.isNullOrEmpty() && value.length <= max && value.all { it in '!'..'~' }
    }
}
