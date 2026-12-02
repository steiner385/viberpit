package com.viberpit.android.auth

import com.viberpit.android.web.NavigationPolicy
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.OkHttpClient
import okhttp3.Request
import java.io.IOException
import java.util.concurrent.TimeUnit

/** Attaches the device token to native API calls (Plans 2–4 route every call through here). */
class DeviceAuth(
    private val store: DeviceTokenStore,
    private val client: OkHttpClient = defaultClient,
) {
    /**
     * Returns [request] with `Authorization: Bearer <token>` for [origin]'s token. The token is
     * only ever sent to its own origin: a request to any other origin comes back untouched.
     */
    suspend fun authorize(origin: String, request: Request): Request {
        if (!NavigationPolicy.isSameOrigin(origin, request.url.toString())) return request
        val token = store.get(origin) ?: return request
        return request.newBuilder().header("Authorization", "Bearer ${token.token}").build()
    }

    /** A 401 means revoked or expired: forget it so the next page load re-runs the web handshake. */
    suspend fun onUnauthorized(origin: String) {
        store.clear(origin)
    }

    /**
     * Asks the server whether [origin]'s stored token still works (`GET /api/auth/me`, on the
     * device-token allowlist) and forgets it on 401. Run before the page loads so a token revoked
     * in Settings › Devices is re-minted by that load's handshake. Any other outcome — success,
     * 403/5xx, network error — keeps the token: only the server's "not valid" clears it.
     * Returns true only when it cleared the token (the caller reloads so the handshake re-mints).
     */
    suspend fun revalidate(origin: String): Boolean {
        // Best effort, run from the activity's lifecycleScope: a Keystore or vendor provider
        // failure must cost a revalidation, never crash the app.
        try {
            if (store.get(origin) == null) return false
            val request = authorize(origin, Request.Builder().url("$origin$AUTH_ME_PATH").build())
            val code = withContext(Dispatchers.IO) {
                try {
                    client.newCall(request).execute().use { it.code }
                } catch (_: IOException) {
                    null
                }
            }
            if (code != 401) return false
            onUnauthorized(origin)
            return true
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            // Keep the token; the next launch tries again.
            return false
        }
    }

    private companion object {
        const val AUTH_ME_PATH = "/api/auth/me"

        /** No redirects: a bearer request must never be replayed to wherever a 3xx points. */
        val defaultClient: OkHttpClient = OkHttpClient.Builder()
            .connectTimeout(5, TimeUnit.SECONDS)
            .callTimeout(5, TimeUnit.SECONDS)
            .followRedirects(false)
            .followSslRedirects(false)
            .build()
    }
}
