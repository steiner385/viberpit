package com.viberpit.android.voice

import com.viberpit.android.BuildConfig
import com.viberpit.android.auth.DeviceAuth
import com.viberpit.android.auth.DeviceTokenStore
import com.viberpit.android.auth.TokenLookup
import com.viberpit.android.server.ServerUrl
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.channelFlow
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import java.util.concurrent.TimeUnit
import kotlin.math.min

/**
 * Read-only client for the server's device watch (`/ws` with the device token). [frames] is cold:
 * collecting connects, cancelling closes. The client never sends a data frame (the server closes
 * 1008 on one); only OkHttp's protocol pings go out. Reconnects with jittered exponential backoff.
 *
 * Only [DeviceAuth.revalidate] may clear a token: a handshake refusal (401/403) or a 1008 close
 * triggers it, and only a real 401 there ends the flow with [WatchFrame.SignedOut].
 *
 * An [origin] that [ServerUrl.normalize] does not admit yields an empty flow and no request.
 */
class WatchSocket(
    private val origin: String,
    private val tokens: DeviceTokenStore,
    private val auth: DeviceAuth,
    client: OkHttpClient,
    private val debug: Boolean = BuildConfig.DEBUG,
    private val sleep: suspend (Long) -> Unit = { delay(it) },
    private val now: () -> Long = System::currentTimeMillis,
    /** Uniform in [0, 1). */
    private val random: () -> Double = Math::random,
) {
    // No redirects: a bearer request is never replayed elsewhere. Pings keep the link alive.
    private val http = client.newBuilder()
        .pingInterval(PING_S, TimeUnit.SECONDS)
        .followRedirects(false)
        .followSslRedirects(false)
        .build()

    private sealed interface Event {
        data object Opened : Event
        data class Text(val text: String) : Event
        data class Ended(val code: Int?, val httpCode: Int?) : Event
    }

    fun frames(): Flow<WatchFrame> = channelFlow {
        if (ServerUrl.normalize(origin, debug).getOrNull() != origin) return@channelFlow
        var attempt = 0
        while (true) {
            when (tokens.lookup(origin)) {
                TokenLookup.Absent -> {
                    send(WatchFrame.SignedOut)
                    return@channelFlow
                }
                // Keystore unhappy: not signed out, not connectable; retry on the schedule.
                TokenLookup.Unavailable -> Unit
                is TokenLookup.Present -> {
                    val end = connectOnce { send(it) }
                    if (end.maybeRevoked && auth.revalidate(origin)) {
                        send(WatchFrame.SignedOut)
                        return@channelFlow
                    }
                    if (end.connectedMs >= RESET_AFTER_MS) attempt = 0
                }
            }
            attempt++
            send(WatchFrame.Reconnecting(attempt))
            sleep(backoffMs(attempt))
        }
    }

    private class End(val maybeRevoked: Boolean, val connectedMs: Long)

    /** One connection: forwards frames until it ends, then reports how it ended. */
    private suspend fun connectOnce(emit: suspend (WatchFrame) -> Unit): End {
        // The http(s) form of the URL: OkHttp upgrades it to ws(s), and DeviceAuth's same-origin check sees it.
        val request = auth.authorize(origin, Request.Builder().url("$origin/ws").build())
        if (request.header("Authorization") == null) return End(false, 0)
        val events = Channel<Event>(Channel.UNLIMITED)
        val socket = http.newWebSocket(
            request,
            object : WebSocketListener() {
                override fun onOpen(webSocket: WebSocket, response: Response) {
                    events.trySend(Event.Opened)
                }

                override fun onMessage(webSocket: WebSocket, text: String) {
                    events.trySend(Event.Text(text))
                }

                override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                    webSocket.close(NORMAL_CLOSE, null)
                    events.trySend(Event.Ended(code, null))
                }

                override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                    events.trySend(Event.Ended(code, null))
                }

                override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                    events.trySend(Event.Ended(null, response?.code))
                }
            },
        )
        var openedAt: Long? = null
        try {
            for (event in events) {
                when (event) {
                    Event.Opened -> {
                        openedAt = now()
                        emit(WatchFrame.Connected)
                    }
                    is Event.Text -> WatchFrame.parse(event.text)?.let { emit(it) }
                    is Event.Ended -> {
                        val refused = event.httpCode == 401 || event.httpCode == 403
                        return End(refused || event.code == POLICY_VIOLATION, openedAt?.let { now() - it } ?: 0)
                    }
                }
            }
            return End(false, 0)
        } finally {
            socket.cancel()
            events.close()
        }
    }

    /** 1, 2, 4 … s capped at 60 s, ±20 % jitter. */
    private fun backoffMs(attempt: Int): Long {
        val base = min(MAX_BACKOFF_MS, BASE_BACKOFF_MS shl min(attempt - 1, 10))
        return (base * (1 + (random() * 2 - 1) * JITTER)).toLong()
    }

    private companion object {
        const val PING_S = 30L
        const val BASE_BACKOFF_MS = 1_000L
        const val MAX_BACKOFF_MS = 60_000L
        const val RESET_AFTER_MS = 60_000L
        const val JITTER = 0.2
        const val NORMAL_CLOSE = 1000
        const val POLICY_VIOLATION = 1008
    }
}
