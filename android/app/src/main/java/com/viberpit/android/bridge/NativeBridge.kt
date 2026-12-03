package com.viberpit.android.bridge

import com.viberpit.android.auth.DeviceToken
import com.viberpit.android.auth.DeviceTokenStore
import com.viberpit.android.auth.TokenLookup
import com.viberpit.android.push.PushPayload
import com.viberpit.android.push.PushRecordStore
import com.viberpit.android.push.PushState
import com.viberpit.android.share.ShareInbox
import com.viberpit.android.share.ShareLimits
import com.viberpit.android.web.NavigationPolicy
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import java.util.Base64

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
    /** The voice methods' target; without it they answer an error and `"voice"` is never offered. */
    private val voice: VoiceBridge? = null,
    /** The share methods' source; without it they answer an error and `"share"` is never offered. */
    private val share: ShareInbox? = null,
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
        "startVoice" -> {
            if (!voice().start()) throw BadArgument("voice did not start")
            JSONObject.NULL
        }
        "stopVoice" -> {
            voice().stop()
            JSONObject.NULL
        }
        "followSession" -> {
            // It becomes one path segment of the tap's deep link (`/session/<id>`).
            val sessionId = (args.opt(0) as? String)
                ?.takeIf { PushPayload.isSafeId(it) && it.length <= MAX_ID && SESSION_ID.matches(it) }
                ?: throw BadArgument("invalid session id")
            val title = plainTitle(args.opt(1))
            if (!voice().follow(sessionId, title)) throw BadArgument("could not follow")
            JSONObject.NULL
        }
        "unfollowSession" -> {
            voice().unfollow()
            JSONObject.NULL
        }
        "pendingShare" -> share().pending(serverOrigin)?.let { pending ->
            JSONObject()
                .put("id", pending.id)
                .put("text", pending.text ?: JSONObject.NULL)
                .put(
                    "files",
                    JSONArray(pending.files.map { JSONObject().put("name", it.name).put("mime", it.mime).put("size", it.size) }),
                )
                .toString()
        } ?: "null"
        "readShareChunk" -> {
            val inbox = share()
            val shareId = shareId(args.opt(0))
            val fileIndex = decimal(args.opt(1), ShareLimits.MAX_FILES - 1L)?.toInt() ?: throw BadArgument("invalid file index")
            val offset = decimal(args.opt(2), ShareLimits.MAX_FILE_BYTES) ?: throw BadArgument("invalid offset")
            val chunk = inbox.readChunk(serverOrigin, shareId, fileIndex, offset) ?: throw BadArgument("unknown share")
            // The contract's chunk size bounds every reply, whatever the inbox hands back.
            if (chunk.size > ShareLimits.CHUNK_BYTES) throw BadArgument("chunk too large")
            // The basic encoder never wraps lines (android.util.Base64.NO_WRAP's behaviour).
            Base64.getEncoder().encodeToString(chunk)
        }
        "finishShare" -> {
            val inbox = share()
            inbox.finish(serverOrigin, shareId(args.opt(0)))
            JSONObject.NULL
        }
        else -> throw BadArgument("unknown method")
    }

    private fun voice(): VoiceBridge = voice ?: throw BadArgument("voice unavailable")

    private fun share(): ShareInbox = share ?: throw BadArgument("share unavailable")

    private suspend fun capabilities(): List<String> = buildList {
        val push = pushRecords?.let { withContext(Dispatchers.IO) { it.get(serverOrigin) } }
        if (push?.state == PushState.Active) add(BridgeContract.CAPABILITY_NOTIFICATIONS)
        // Never waits on the server's config: the cached answer (a check starts in the background).
        if (voice?.supported() == true) add(BridgeContract.CAPABILITY_VOICE)
        if (share != null) add(BridgeContract.CAPABILITY_SHARE)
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
            "startVoice" to 0,
            "stopVoice" to 0,
            "followSession" to 2,
            "unfollowSession" to 0,
            "pendingShare" to 0,
            "readShareChunk" to 3,
            "finishShare" to 1,
        )

        /** The message that calls web method [method] (contract `webMethods`) on the page: `{method, args}`, no id. */
        fun webCall(method: String, vararg args: String): String =
            JSONObject().put("method", method).put("args", JSONArray(args.toList())).toString()

        private const val MAX_ID = 128
        private const val MAX_TOKEN = 4096
        private const val MAX_TITLE = 80
        private val SESSION_ID = Regex("[A-Za-z0-9._:-]+")
        private val SHARE_ID = Regex("[A-Za-z0-9-]{1,64}")

        /** Unsigned decimal, no sign, spaces, exponent or leading zeros. */
        private val DECIMAL = Regex("0|[1-9][0-9]{0,15}")

        private fun shareId(value: Any?): String =
            (value as? String)?.takeIf { SHARE_ID.matches(it) } ?: throw BadArgument("invalid share id")

        /** A strictly-parsed decimal string in `0..max`, or null. */
        private fun decimal(value: Any?, max: Long): Long? =
            (value as? String)?.takeIf { DECIMAL.matches(it) }?.toLongOrNull()?.takeIf { it <= max }

        /** A session title for a notification: plain text on one line, at most [MAX_TITLE] chars. */
        private fun plainTitle(value: Any?): String {
            if (value !is String) throw BadArgument("invalid title")
            return value.map { if (it.isISOControl()) ' ' else it }.joinToString("")
                .replace(Regex("\\s+"), " ").trim().take(MAX_TITLE)
                // Never end on half a surrogate pair.
                .let { if (it.lastOrNull()?.isHighSurrogate() == true) it.dropLast(1) else it }
        }

        /** Non-empty printable ASCII without spaces: it ends up in an HTTP header. */
        private fun headerSafe(value: Any?, max: Int): String {
            if (value !is String || value.isEmpty() || value.length > max || !value.all { it in '!'..'~' }) {
                throw BadArgument("invalid token argument")
            }
            return value
        }
    }
}
