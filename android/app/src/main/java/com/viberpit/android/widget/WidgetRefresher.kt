package com.viberpit.android.widget

import android.content.Context
import com.viberpit.android.auth.DeviceApi
import com.viberpit.android.auth.DeviceApi.Outcome
import com.viberpit.android.auth.DeviceAuth
import com.viberpit.android.auth.DeviceToken
import com.viberpit.android.auth.DeviceTokenStore
import com.viberpit.android.auth.TokenLookup
import com.viberpit.android.server.ServerStore
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.flow.first
import okhttp3.OkHttpClient
import java.util.concurrent.TimeUnit

/**
 * One widget refresh for the active server: `GET /api/config` (is `nativeApp.attention` served?),
 * then `GET /api/sessions/attention`, both with the device token ([DeviceApi] never sends without
 * it, so only an authenticated 401 can clear a token). Exactly one attempt; WorkManager owns any
 * retry. Never throws: anything unexpected is a failed refresh.
 *
 * A failed refresh is [WidgetState.NoCounts], settled against [last] ([WidgetState.settle]): the
 * same origin's last counts come back marked stale, never another origin's.
 */
class WidgetRefresher(
    private val servers: ServerStore,
    private val tokens: DeviceTokenStore,
    /** The widget's last stored state ([WidgetStore.current]). */
    private val last: suspend () -> WidgetState,
    client: OkHttpClient = defaultClient,
    private val clock: () -> Long = System::currentTimeMillis,
) {
    private val auth = DeviceAuth(tokens, client)
    private val api = DeviceApi(auth, client)

    suspend fun refresh(): WidgetState {
        val origin = servers.active.first()?.origin ?: return WidgetState.NoServer
        return try {
            fetch(origin)
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            failed(origin)
        }
    }

    private suspend fun fetch(origin: String): WidgetState {
        when (tokens.lookup(origin)) {
            TokenLookup.Absent -> return WidgetState.SignIn(origin)
            // Never call without the bearer: the 401 would clear a token that is only unreadable now.
            TokenLookup.Unavailable -> return failed(origin)
            is TokenLookup.Present -> Unit
        }
        when (val r = api.config(origin)) {
            is Outcome.Ok -> if (!DeviceApi.flag(r.json, ATTENTION_FLAG)) return WidgetState.ServerTooOld(origin)
            is Outcome.Unauthorized -> return signedOut(origin, r.token)
            is Outcome.Failed -> return failed(origin)
        }
        return when (val r = api.get(origin, ATTENTION_PATH)) {
            is Outcome.Ok -> WidgetCounts.parse(r.json.toString())
                ?.let { WidgetState.Counts(origin, WidgetState.host(origin), it, clock(), stale = false) }
                ?: failed(origin)
            is Outcome.Unauthorized -> signedOut(origin, r.token)
            is Outcome.Failed -> if (r.code == 403 || r.code == 404) WidgetState.ServerTooOld(origin) else failed(origin)
        }
    }

    /** 401 on a request that carried the token: revoked or expired. */
    private suspend fun signedOut(origin: String, token: DeviceToken): WidgetState {
        auth.onUnauthorized(origin, token)
        return WidgetState.SignIn(origin)
    }

    private suspend fun failed(origin: String): WidgetState = WidgetState.settle(last(), WidgetState.NoCounts(origin))

    companion object {
        const val ATTENTION_PATH = "/api/sessions/attention"
        const val ATTENTION_FLAG = "attention"
        const val ATTENTION_TIMEOUT_MS = 10_000L

        /** [DeviceApi.defaultClient] (no redirects) with the summary's 10 s call timeout. */
        val defaultClient: OkHttpClient = DeviceApi.defaultClient.newBuilder()
            .callTimeout(ATTENTION_TIMEOUT_MS, TimeUnit.MILLISECONDS)
            .build()

        fun forContext(context: Context): WidgetRefresher {
            val app = context.applicationContext
            return WidgetRefresher(ServerStore.get(app), DeviceTokenStore.get(app), WidgetStore.get(app)::current)
        }
    }
}
