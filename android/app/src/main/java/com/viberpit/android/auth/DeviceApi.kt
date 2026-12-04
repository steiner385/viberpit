package com.viberpit.android.auth

import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONException
import org.json.JSONObject
import java.io.IOException
import java.util.concurrent.TimeUnit

/**
 * JSON calls to a server's SPA API with the device token ([DeviceAuth]): push registration and
 * the native-app capability read (`GET /api/config`) share this one client.
 *
 * It never clears a token: what a 401 means is the caller's decision.
 */
class DeviceApi(
    private val auth: DeviceAuth,
    private val client: OkHttpClient = defaultClient,
) {
    sealed interface Outcome {
        data class Ok(val json: JSONObject) : Outcome
        /** A 401 for [token], the one the request carried: what a caller may clear ([DeviceAuth.onUnauthorized]). */
        data class Unauthorized(val token: DeviceToken) : Outcome
        data class Failed(val code: Int?, val message: String) : Outcome
    }

    suspend fun get(origin: String, path: String): Outcome =
        send(origin, Request.Builder().url("$origin$path").header("Accept", "application/json").build())

    /** `GET /api/config`. */
    suspend fun config(origin: String): Outcome = get(origin, CONFIG_PATH)

    /**
     * Boolean [key] of `nativeApp` in `GET /api/config`: true or false from a readable config (a
     * missing key is false: the server predates it), null when the config could not be read. A 401
     * is null too; this read never acts on it.
     */
    suspend fun nativeAppFlag(origin: String, key: String): Boolean? = try {
        when (val r = config(origin)) {
            is Outcome.Ok -> flag(r.json, key)
            else -> null
        }
    } catch (e: CancellationException) {
        throw e
    } catch (_: Exception) {
        null
    }

    /**
     * Every call carries the device token or is not made: an unauthenticated request would 401
     * and a caller could clear a token that is only unreadable right now.
     */
    suspend fun send(origin: String, request: Request): Outcome {
        val authorized = auth.authorized(origin, request) ?: return Outcome.Failed(null, KEYSTORE_BUSY)
        return withContext(Dispatchers.IO) {
            try {
                client.newCall(authorized.request).execute().use { response ->
                    when {
                        response.code == 401 -> Outcome.Unauthorized(authorized.token)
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
        const val CONFIG_PATH = "/api/config"
        const val KEYSTORE_BUSY = "this phone couldn't read its sign-in just now. Try again."

        /** No redirects: a bearer request must never be replayed to wherever a 3xx points. */
        val defaultClient: OkHttpClient = OkHttpClient.Builder()
            .connectTimeout(10, TimeUnit.SECONDS)
            .callTimeout(15, TimeUnit.SECONDS)
            .followRedirects(false)
            .followSslRedirects(false)
            .build()

        /** The `nativeApp` object of a `/api/config` body (null when absent); callers read their own keys from it. */
        fun nativeApp(config: JSONObject): JSONObject? = config.optJSONObject("nativeApp")

        /** Boolean [key] of a readable config's `nativeApp` (missing = false); [nativeAppFlag] for callers that need no other outcome. */
        fun flag(config: JSONObject, key: String): Boolean = nativeApp(config)?.optBoolean(key, false) == true
    }
}
