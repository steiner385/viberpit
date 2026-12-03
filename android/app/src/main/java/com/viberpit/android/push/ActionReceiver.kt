package com.viberpit.android.push

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.util.Base64
import androidx.core.app.RemoteInput
import androidx.core.content.edit
import com.viberpit.android.auth.DeviceAuth
import com.viberpit.android.auth.DeviceTokenStore
import com.viberpit.android.auth.TokenLookup
import com.viberpit.android.server.ServerStore
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.launch
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.withTimeoutOrNull
import okhttp3.Call
import okhttp3.Callback
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import org.json.JSONException
import org.json.JSONObject
import java.io.IOException
import java.security.SecureRandom
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit
import kotlin.coroutines.resumeWithException

/** One tap on a notification action. [toString] leaves out the reply [text]. */
data class ActionRequest(
    val type: Type,
    val origin: String,
    val sessionId: String,
    val permId: String?,
    val text: String?,
    /** The notification's tag: the outcome replaces it in place. */
    val tag: String,
    /** The notification's deep link, opened by tapping the outcome. */
    val url: String?,
) {
    enum class Type { Approve, Deny, Reply }

    val channel: Channel get() = if (type == Type.Reply) Channel.NEEDS_YOU else Channel.PERMISSION

    override fun toString(): String = "ActionRequest(type=$type, tag=$tag)"

    companion object {
        fun approve(origin: String, sessionId: String, permId: String, tag: String, url: String?) =
            ActionRequest(Type.Approve, origin, sessionId, permId, null, tag, url)

        fun deny(origin: String, sessionId: String, permId: String, tag: String, url: String?) =
            ActionRequest(Type.Deny, origin, sessionId, permId, null, tag, url)

        fun reply(origin: String, sessionId: String, text: String, tag: String, url: String?) =
            ActionRequest(Type.Reply, origin, sessionId, null, text, tag, url)

        /**
         * Null for anything that is not a complete action. Approve/Deny come from immutable
         * PendingIntents, so their extras are this app's own. A Reply's PendingIntent is mutable
         * (RemoteInput writes into it) and whoever fires it can fill in extras, so a Reply reads
         * only the RemoteInput text from it; where it goes comes from [targets] by the nonce in its
         * data URI (which fill-in cannot replace). Needs non-blank text; consumes the nonce.
         */
        fun fromIntent(intent: Intent, targets: ReplyTargets): ActionRequest? {
            if (intent.action == ActionReceiver.ACTION_REPLY) {
                val text = RemoteInput.getResultsFromIntent(intent)
                    ?.getCharSequence(ActionReceiver.KEY_REPLY_TEXT)?.toString()?.trim()
                if (text.isNullOrEmpty()) return null
                val target = targets.take(intent.data) ?: return null
                return reply(target.origin, target.sessionId, text, target.tag, target.url)
            }
            val origin = intent.getStringExtra(ActionReceiver.EXTRA_ORIGIN) ?: return null
            val sessionId = intent.getStringExtra(ActionReceiver.EXTRA_SESSION_ID)?.takeIf { PushPayload.isSafeId(it) } ?: return null
            val permId = intent.getStringExtra(ActionReceiver.EXTRA_PERM_ID)?.takeIf { PushPayload.isSafeId(it) } ?: return null
            val tag = intent.getStringExtra(ActionReceiver.EXTRA_TAG) ?: return null
            val url = intent.getStringExtra(ActionReceiver.EXTRA_URL)
            return when (intent.action) {
                ActionReceiver.ACTION_APPROVE -> approve(origin, sessionId, permId, tag, url)
                ActionReceiver.ACTION_DENY -> deny(origin, sessionId, permId, tag, url)
                else -> null
            }
        }
    }
}

/**
 * Where each Reply goes, app-private (SharedPreferences, so it outlives the process like the
 * notification does) and keyed by an unguessable nonce that only the Reply PendingIntent's data
 * URI carries. Single use; entries older than a week are pruned.
 */
class ReplyTargets(context: Context) {
    data class Target(val origin: String, val sessionId: String, val tag: String, val url: String?)

    private val prefs = context.applicationContext.getSharedPreferences(FILE, Context.MODE_PRIVATE)

    /** Stores [target]; returns the data URI for its PendingIntent. */
    fun put(target: Target, now: Long = System.currentTimeMillis()): Uri {
        val nonce = ByteArray(16).also { random.nextBytes(it) }
            .let { Base64.encodeToString(it, Base64.URL_SAFE or Base64.NO_PADDING or Base64.NO_WRAP) }
        val json = JSONObject()
            .put("origin", target.origin).put("sessionId", target.sessionId).put("tag", target.tag)
            .put("at", now)
        target.url?.let { json.put("url", it) }
        val stale = prefs.all.filter { (_, raw) ->
            val at = (raw as? String)?.let { runCatching { JSONObject(it).getLong("at") }.getOrNull() }
            at == null || now - at > MAX_AGE_MS
        }.keys
        // commit, not apply: the notification is posted next and its Reply may outlive this process.
        prefs.edit(commit = true) {
            stale.forEach { remove(it) }
            putString(nonce, json.toString())
        }
        return Uri.Builder().scheme(SCHEME).authority(AUTHORITY).appendPath(nonce).build()
    }

    /** The target for [data] (a URI from [put]), removed so the nonce never sends twice. */
    @Synchronized
    fun take(data: Uri?): Target? {
        if (data?.scheme != SCHEME || data.authority != AUTHORITY) return null
        val nonce = data.pathSegments.singleOrNull() ?: return null
        val raw = prefs.getString(nonce, null) ?: return null
        prefs.edit(commit = true) { remove(nonce) }
        return try {
            val o = JSONObject(raw)
            Target(o.getString("origin"), o.getString("sessionId"), o.getString("tag"), o.optString("url").ifEmpty { null })
        } catch (_: JSONException) {
            null
        }
    }

    private companion object {
        const val FILE = "notification_reply_targets"
        const val SCHEME = "viberpit-notification"
        const val AUTHORITY = "reply"
        const val MAX_AGE_MS = 7L * 24 * 60 * 60 * 1000
        val random = SecureRandom()
    }
}

/** What an action came to, with the copy the notification is replaced by. */
enum class ActionOutcome(val copy: String, val success: Boolean) {
    Approved("Approved", true),
    Denied("Denied", true),
    Sent("Sent", true),

    /** 404/409: answered here, on the web or on another device before this tap landed. */
    AlreadyAnswered("Already answered", false),
    SignIn("Sign in to ViberPit to answer", false),
    Unreachable("Couldn't reach the server — tap to open", false),

    /** Reply 404: the session is gone. */
    SessionNotFound("Session not found — open ViberPit", false),

    /** Reply 409: the session exists but would not take the prompt (can't resume, refused). */
    SendFailed("Couldn't send — open ViberPit", false),

    /** Any other refusal (403 another identity, 5xx), an unreadable sign-in or an unsaved server; sw.js copy. */
    Failed("Couldn't answer — open ViberPit", false),
}

fun interface ActionPerformer {
    suspend fun perform(request: ActionRequest): ActionOutcome
}

/**
 * One answer, capped at [timeoutMs]: a timeout reads [ActionOutcome.Unreachable] and any failure
 * [ActionOutcome.Failed] (a Keystore or provider failure costs this answer, never the process).
 * The caller's own cancellation is always rethrown.
 */
suspend fun ActionPerformer.performCapped(request: ActionRequest, timeoutMs: Long = ActionReceiver.TIMEOUT_MS): ActionOutcome =
    try {
        withTimeoutOrNull(timeoutMs) { perform(request) } ?: ActionOutcome.Unreachable
    } catch (e: CancellationException) {
        throw e
    } catch (_: Exception) {
        ActionOutcome.Failed
    }

/**
 * Answers through the SPA's own endpoints (both on `DEVICE_ROUTE_ALLOW`), with the device token:
 * `POST /api/sessions/{id}/permissions/{permId}` `{decision}` and `POST /api/sessions/{id}/prompt`
 * `{text}`. One request per tap, never retried: the server decides whether the card is still
 * pending, so a card answered elsewhere comes back 404 and nothing is approved twice.
 */
class ActionClient(
    private val tokens: DeviceTokenStore,
    private val servers: ServerStore,
    private val client: OkHttpClient = defaultClient,
) : ActionPerformer {
    private val auth = DeviceAuth(tokens, client)

    override suspend fun perform(request: ActionRequest): ActionOutcome {
        // Only a server the user saved; a removed one (or anything else) never gets a request.
        if (!servers.isSaved(request.origin)) return ActionOutcome.Failed
        when (tokens.lookup(request.origin)) {
            TokenLookup.Absent -> return ActionOutcome.SignIn
            // Never call without the bearer: the 401 would clear a token that is only unreadable now.
            TokenLookup.Unavailable -> return ActionOutcome.Failed
            is TokenLookup.Present -> Unit
        }
        val http = try {
            build(request)
        } catch (_: IllegalArgumentException) {
            return ActionOutcome.Failed
        }
        val authorized = auth.authorize(request.origin, http)
        if (authorized.header("Authorization") == null) return ActionOutcome.Failed
        val code = try {
            client.newCall(authorized).await().use { it.code }
        } catch (_: IOException) {
            return ActionOutcome.Unreachable
        }
        return when {
            code in 200..299 -> when (request.type) {
                ActionRequest.Type.Approve -> ActionOutcome.Approved
                ActionRequest.Type.Deny -> ActionOutcome.Denied
                ActionRequest.Type.Reply -> ActionOutcome.Sent
            }
            code == 401 -> {
                auth.onUnauthorized(request.origin)
                ActionOutcome.SignIn
            }
            request.type == ActionRequest.Type.Reply && code == 404 -> ActionOutcome.SessionNotFound
            request.type == ActionRequest.Type.Reply && code == 409 -> ActionOutcome.SendFailed
            code == 404 || code == 409 -> ActionOutcome.AlreadyAnswered
            else -> ActionOutcome.Failed
        }
    }

    private fun build(request: ActionRequest): Request {
        require(PushPayload.isSafeId(request.sessionId))
        if (request.type != ActionRequest.Type.Reply) require(PushPayload.isSafeId(request.permId))
        val sessions = request.origin.toHttpUrl().newBuilder()
            .addPathSegment("api").addPathSegment("sessions").addPathSegment(request.sessionId)
        val (url, body) = when (request.type) {
            ActionRequest.Type.Reply -> sessions.addPathSegment("prompt").build() to
                JSONObject().put("text", request.text.orEmpty())
            else -> sessions.addPathSegment("permissions").addPathSegment(request.permId.orEmpty()).build() to
                JSONObject().put("decision", if (request.type == ActionRequest.Type.Approve) "allow" else "deny")
        }
        return Request.Builder().url(url).post(body.toString().toRequestBody(JSON)).build()
    }

    private companion object {
        val JSON = "application/json".toMediaType()

        /** Inside [ActionReceiver.TIMEOUT_MS]. No redirects: a bearer request is never replayed elsewhere. */
        val defaultClient: OkHttpClient = OkHttpClient.Builder()
            .connectTimeout(5, TimeUnit.SECONDS)
            .callTimeout(7, TimeUnit.SECONDS)
            .followRedirects(false)
            .followSslRedirects(false)
            .build()
    }
}

/** Enqueues the call and cancels it with the coroutine, so the receiver's cap really stops it. */
private suspend fun Call.await(): Response = suspendCancellableCoroutine { cont ->
    cont.invokeOnCancellation { cancel() }
    enqueue(
        object : Callback {
            override fun onFailure(call: Call, e: IOException) = cont.resumeWithException(e)
            override fun onResponse(call: Call, response: Response) =
                cont.resume(response) { _, value, _ -> value.close() }
        },
    )
}

/**
 * Approve / Deny / Reply from a notification, answered in place: the notification is replaced
 * by the outcome ([ActionOutcome.copy]). Not exported; reached only through this app's
 * PendingIntents. Runs under `goAsync()` with an 8 s cap. Nothing of the reply text is logged.
 */
class ActionReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val app = context.applicationContext
        val request = ActionRequest.fromIntent(intent, ReplyTargets(app)) ?: return
        // A second tap while the first is in flight is dropped (the server would say "already answered").
        if (!inFlight.add(request.tag)) return
        val pending: PendingResult? = goAsync()
        PushRegistrar.scope.launch {
            try {
                handle(request, ActionClient(DeviceTokenStore.get(app), ServerStore.get(app)), NotificationRenderer(app))
            } finally {
                inFlight.remove(request.tag)
                pending?.finish()
            }
        }
    }

    companion object {
        const val ACTION_APPROVE = "com.viberpit.android.push.action.APPROVE"
        const val ACTION_DENY = "com.viberpit.android.push.action.DENY"
        const val ACTION_REPLY = "com.viberpit.android.push.action.REPLY"
        const val EXTRA_ORIGIN = "origin"
        const val EXTRA_SESSION_ID = "sessionId"
        const val EXTRA_PERM_ID = "permId"
        const val EXTRA_TAG = "tag"
        const val EXTRA_URL = "url"
        const val KEY_REPLY_TEXT = "reply_text"

        /** goAsync() allows ~10 s for a foreground broadcast; the answer must land inside it. */
        const val TIMEOUT_MS = 8_000L

        private val inFlight: MutableSet<String> = ConcurrentHashMap.newKeySet()

        suspend fun handle(
            request: ActionRequest,
            performer: ActionPerformer,
            renderer: NotificationRenderer,
            timeoutMs: Long = TIMEOUT_MS,
        ) {
            renderer.showOutcome(request, performer.performCapped(request, timeoutMs))
        }
    }
}
