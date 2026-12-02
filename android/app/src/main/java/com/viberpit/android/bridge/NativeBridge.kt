package com.viberpit.android.bridge

import com.viberpit.android.auth.DeviceToken
import com.viberpit.android.auth.DeviceTokenStore
import com.viberpit.android.auth.TokenLookup
import com.viberpit.android.push.PushRecordStore
import com.viberpit.android.push.PushState
import com.viberpit.android.web.NavigationPolicy
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject

/**
 * The native half of `window.ViberPitAndroid`, carried over `addWebMessageListener` (see
 * [BridgeContract.TRANSPORT]). The web posts `{id, method, args}`; [handle] answers `{id, result}`
 * or `{id, error}`. The host passes only messages [accepts] lets through. Nothing returns the token.
 */
class NativeBridge(
    private val serverOrigin: String,
    private val tokenStore: DeviceTokenStore,
    private val pushRecords: PushRecordStore? = null,
    /** Runs after a token is stored: the handshake just (re-)minted one, so push can register. */
    private val onTokenStored: () -> Unit = {},
) {
    /**
     * Defence in depth on top of the listener's origin rule: only the server origin's main frame.
     * Subframes are refused even when same-origin — nothing the bridge offers is theirs to call.
     */
    fun accepts(sourceOrigin: String, isMainFrame: Boolean): Boolean =
        isMainFrame && NavigationPolicy.isSameOrigin(serverOrigin, sourceOrigin)

    /** The reply to post back, or null when the message carries no usable `id` (nothing to answer). */
    suspend fun handle(message: String?): String? {
        val request = try {
            JSONObject(message ?: return null)
        } catch (_: JSONException) {
            return null
        }
        val id = request.opt("id")?.takeIf { it is String || it is Number } ?: return null
        val reply = JSONObject().put("id", id)
        val method = request.optString("method")
        val args = request.optJSONArray("args") ?: JSONArray()
        if (METHOD_ARITY[method] != args.length()) return reply.put("error", "unknown method or wrong arity").toString()
        return try {
            reply.put("result", invoke(method, args)).toString()
        } catch (e: CancellationException) {
            throw e
        } catch (e: BadArgument) {
            reply.put("error", e.message).toString()
        } catch (_: Exception) {
            // A Keystore/DataStore failure is reported, never surfaced raw into page JS.
            reply.put("error", "native storage unavailable").toString()
        }
    }

    private suspend fun invoke(method: String, args: JSONArray): Any = when (method) {
        "bridgeVersion" -> BridgeContract.VERSION.toString()
        "capabilities" -> JSONArray(capabilities()).toString()
        "hasDeviceToken" -> when (withContext(Dispatchers.IO) { tokenStore.lookup(serverOrigin) }) {
            is TokenLookup.Present -> "true"
            TokenLookup.Absent -> "false"
            // Not "false": the web would mint a fresh server token on every load while the
            // Keystore is unhappy, piling up rows. An error reply makes it skip the mint.
            TokenLookup.Unavailable -> throw StorageUnavailable()
        }
        "storeDeviceToken" -> {
            val id = headerSafe(args.opt(0), MAX_ID)
            val token = headerSafe(args.opt(1), MAX_TOKEN)
            withContext(Dispatchers.IO) { tokenStore.put(serverOrigin, DeviceToken(id, token)) }
            onTokenStored()
            JSONObject.NULL
        }
        else -> throw BadArgument("unknown method")
    }

    private suspend fun capabilities(): List<String> {
        val push = pushRecords?.let { withContext(Dispatchers.IO) { it.get(serverOrigin) } }
        return if (push?.state == PushState.Active) listOf(BridgeContract.CAPABILITY_NOTIFICATIONS) else emptyList()
    }

    private class BadArgument(message: String) : Exception(message)

    /** Answered by [handle]'s storage-failure branch: `{id, error: "native storage unavailable"}`. */
    private class StorageUnavailable : Exception()

    companion object {
        /** Contract `nativeMethods`: name -> argument count. */
        val METHOD_ARITY: Map<String, Int> = mapOf(
            "bridgeVersion" to 0,
            "capabilities" to 0,
            "storeDeviceToken" to 2,
            "hasDeviceToken" to 0,
        )

        private const val MAX_ID = 128
        private const val MAX_TOKEN = 4096

        /** Non-empty printable ASCII without spaces: it ends up in an HTTP header. */
        private fun headerSafe(value: Any?, max: Int): String {
            if (value !is String || value.isEmpty() || value.length > max || !value.all { it in '!'..'~' }) {
                throw BadArgument("invalid token argument")
            }
            return value
        }
    }
}
