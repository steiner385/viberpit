package com.viberpit.android.push

import android.content.Context
import com.viberpit.android.auth.DeviceAuth
import com.viberpit.android.auth.DeviceTokenStore
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.withContext
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONException
import org.json.JSONObject
import org.unifiedpush.android.connector.FailedReason
import java.io.IOException
import java.util.concurrent.TimeUnit

/**
 * Registers this phone for one server's push through UnifiedPush and hands the endpoint to the
 * server's existing Web Push subscription API, authenticated with the device token ([DeviceAuth]).
 * The UnifiedPush instance name is the server origin, so each saved server has its own endpoint.
 *
 * Calls only SPA endpoints on `DEVICE_ROUTE_ALLOW`: `GET /api/config`, `GET /api/push/config`,
 * `POST` and `DELETE /api/push/subscribe`. A 401 from any of them forgets the token
 * ([DeviceAuth.onUnauthorized]) and this phone's registration, and the state becomes
 * [PushState.NeedsSignIn].
 */
class PushRegistrar(
    private val tokens: DeviceTokenStore,
    private val records: PushRecordStore,
    private val connector: PushConnector,
    private val client: OkHttpClient = defaultClient,
) {
    private val auth = DeviceAuth(tokens, client)

    /**
     * Starts (or refreshes — UnifiedPush expects a re-register on every start) registration.
     * Returns the state it settled on, or null when the distributor was asked for an endpoint: the
     * stored state then stands until [onNewEndpoint] or [onRegistrationFailed] answers.
     */
    suspend fun register(origin: String): PushState? {
        if (tokens.get(origin) == null) return save(origin, PushState.NeedsSignIn)
        // Before any server call: with no distributor there is nothing to register.
        if (!connector.hasDistributor()) return save(origin, PushState.NoDistributor)

        val config = when (val r = get(origin, CONFIG_PATH)) {
            is Outcome.Ok -> r.json
            Outcome.Unauthorized -> return signedOut(origin)
            is Outcome.Failed -> return save(origin, PushState.Error(r.message))
        }
        val webpush = config.optJSONObject("nativeApp")?.optJSONObject("push")?.optBoolean("webpush", false) ?: false
        if (!webpush) return save(origin, PushState.ServerHasNoPush)

        val pushConfig = when (val r = get(origin, PUSH_CONFIG_PATH)) {
            is Outcome.Ok -> r.json
            Outcome.Unauthorized -> return signedOut(origin)
            is Outcome.Failed -> return save(origin, PushState.Error(r.message))
        }
        val vapid = if (pushConfig.isNull("vapidPublicKey")) "" else pushConfig.optString("vapidPublicKey")
        if (vapid.isBlank() || !pushConfig.optBoolean("enabled", false)) return save(origin, PushState.ServerHasNoPush)

        // One is installed but none was picked: say so rather than "install ntfy".
        if (!connector.selectDistributor()) return save(origin, PushState.Error(NO_PICK))
        try {
            connector.register(origin, vapid)
        } catch (_: IllegalArgumentException) {
            return save(origin, PushState.Error("this server's VAPID key isn't valid."))
        }
        return null
    }

    /** The distributor's endpoint for [origin]: subscribe it on the server (`POST /api/push/subscribe`). */
    suspend fun onNewEndpoint(origin: String, endpoint: String, p256dh: String?, authSecret: String?): PushState {
        if (p256dh.isNullOrEmpty() || authSecret.isNullOrEmpty()) {
            // The server only sends RFC 8291 encrypted Web Push; without keys nothing could be read.
            return save(origin, PushState.Error("your push app gave no encryption keys."))
        }
        if (tokens.get(origin) == null) return save(origin, PushState.NeedsSignIn)
        val body = JSONObject()
            .put("endpoint", endpoint)
            .put("keys", JSONObject().put("p256dh", p256dh).put("auth", authSecret))
            .toString()
            .toRequestBody(JSON)
        val request = Request.Builder().url("$origin$SUBSCRIBE_PATH").post(body).build()
        return when (val r = send(origin, request)) {
            is Outcome.Ok -> {
                val previous = records.get(origin)?.endpoint
                if (previous != null && previous != endpoint) deleteSubscription(origin, previous)
                save(origin, PushState.Active, endpoint)
            }
            Outcome.Unauthorized -> signedOut(origin)
            is Outcome.Failed -> save(
                origin,
                PushState.Error(if (r.code == 409) "this push endpoint is registered to another account." else r.message),
            )
        }
    }

    suspend fun onRegistrationFailed(origin: String, reason: FailedReason): PushState = save(
        origin,
        PushState.Error(
            when (reason) {
                FailedReason.NETWORK -> "your push app has no network. It will retry."
                FailedReason.ACTION_REQUIRED -> "your push app needs attention. Open it, then come back."
                FailedReason.VAPID_REQUIRED -> "your push app requires a VAPID key."
                FailedReason.INTERNAL_ERROR -> "your push app couldn't register."
            },
        ),
    )

    /** The distributor dropped this registration: the server row is dead, remove it. */
    suspend fun onUnregistered(origin: String): PushState {
        records.get(origin)?.endpoint?.let { deleteSubscription(origin, it) }
        val state = if (connector.hasDistributor()) {
            PushState.Error("your push app stopped notifications for this server.")
        } else {
            PushState.NoDistributor
        }
        return save(origin, state, endpoint = null)
    }

    /**
     * Reverses [register]: `DELETE /api/push/subscribe?endpoint=` (best effort — the token is
     * still present here), then the distributor registration and the local record.
     */
    suspend fun unregister(origin: String) {
        records.get(origin)?.endpoint?.let { deleteSubscription(origin, it) }
        connector.unregister(origin)
        records.clear(origin)
    }

    private suspend fun deleteSubscription(origin: String, endpoint: String) {
        val url = "$origin$SUBSCRIBE_PATH".toHttpUrl().newBuilder().addQueryParameter("endpoint", endpoint).build()
        if (send(origin, Request.Builder().url(url).delete().build()) == Outcome.Unauthorized) {
            auth.onUnauthorized(origin)
        }
    }

    /** 401: the token is revoked or expired; the server already dropped its subscriptions. */
    private suspend fun signedOut(origin: String): PushState {
        auth.onUnauthorized(origin)
        connector.unregister(origin)
        return save(origin, PushState.NeedsSignIn, endpoint = null)
    }

    /** Records [state], keeping the endpoint the server holds (a later [unregister] still deletes it). */
    private suspend fun save(origin: String, state: PushState): PushState =
        save(origin, state, records.get(origin)?.endpoint)

    private suspend fun save(origin: String, state: PushState, endpoint: String?): PushState {
        records.put(origin, PushRecord(endpoint, state))
        return state
    }

    private sealed interface Outcome {
        data class Ok(val json: JSONObject) : Outcome
        data object Unauthorized : Outcome
        data class Failed(val code: Int?, val message: String) : Outcome
    }

    private suspend fun get(origin: String, path: String): Outcome =
        send(origin, Request.Builder().url("$origin$path").header("Accept", "application/json").build())

    private suspend fun send(origin: String, request: Request): Outcome {
        val authorized = auth.authorize(origin, request)
        return withContext(Dispatchers.IO) {
            try {
                client.newCall(authorized).execute().use { response ->
                    when {
                        response.code == 401 -> Outcome.Unauthorized
                        !response.isSuccessful -> Outcome.Failed(response.code, "the server answered HTTP ${response.code}.")
                        else -> try {
                            Outcome.Ok(JSONObject(response.body?.string().orEmpty().ifEmpty { "{}" }))
                        } catch (_: JSONException) {
                            Outcome.Failed(response.code, "the server's reply wasn't understood.")
                        }
                    }
                }
            } catch (_: IOException) {
                Outcome.Failed(null, "couldn't reach the server.")
            }
        }
    }

    companion object {
        private const val CONFIG_PATH = "/api/config"
        private const val PUSH_CONFIG_PATH = "/api/push/config"
        private const val SUBSCRIBE_PATH = "/api/push/subscribe"
        internal const val NO_PICK = "no push app was chosen. Reopen ViberPit to pick one."
        private val JSON = "application/json".toMediaType()

        /** Callbacks from [PushService] outlive its 5 s binding; they run here. */
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

        /** No redirects: a bearer request must never be replayed to wherever a 3xx points. */
        private val defaultClient: OkHttpClient = OkHttpClient.Builder()
            .connectTimeout(10, TimeUnit.SECONDS)
            .callTimeout(15, TimeUnit.SECONDS)
            .followRedirects(false)
            .followSslRedirects(false)
            .build()

        /** A registrar outside any activity (the push service, server removal): no distributor picker. */
        fun forContext(context: Context): PushRegistrar {
            val app = context.applicationContext
            return PushRegistrar(DeviceTokenStore.get(app), PushRecordStore.get(app), UnifiedPushConnector(app))
        }
    }
}
