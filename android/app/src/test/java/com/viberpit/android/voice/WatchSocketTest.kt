package com.viberpit.android.voice

import com.viberpit.android.auth.DeviceAuth
import com.viberpit.android.auth.DeviceToken
import com.viberpit.android.auth.TestTokenStores
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.onEach
import kotlinx.coroutines.launch
import kotlinx.coroutines.flow.take
import kotlinx.coroutines.flow.toList
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import okhttp3.OkHttpClient
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.util.UUID

class WatchSocketTest {
    @get:Rule val tmp = TemporaryFolder()
    private val server = MockWebServer()
    private val origin get() = "http://localhost:${server.port}"
    private val client = OkHttpClient()

    @After fun stop() = server.shutdown()

    private fun store() = TestTokenStores.create(File(tmp.root, "t-${UUID.randomUUID()}.preferences_pb"))

    private val delays = mutableListOf<Long>()

    private fun socket(
        store: com.viberpit.android.auth.DeviceTokenStore,
        auth: DeviceAuth = DeviceAuth(store, client),
        origin: String = this.origin,
        clock: () -> Long = System::currentTimeMillis,
        rnd: Double = 0.5,
        onSleep: () -> Unit = {},
    ) = WatchSocket(origin, store, auth, client, debug = true, sleep = { delays += it; onSleep() }, now = clock, random = { rnd })

    private fun accept(onOpen: (WebSocket) -> Unit = {}, onMessage: (WebSocket, String) -> Unit = { _, _ -> }) =
        MockResponse().withWebSocketUpgrade(
            object : WebSocketListener() {
                override fun onOpen(webSocket: WebSocket, response: Response) = onOpen(webSocket)
                override fun onMessage(webSocket: WebSocket, text: String) = onMessage(webSocket, text)
            },
        )

    private suspend fun <T> Flow<T>.firstN(n: Int): List<T> = withTimeout(10_000) { take(n).toList() }

    @Test fun connectCarriesBearerAndNoOrigin() = runBlocking {
        val s = store().also { it.put(origin, DeviceToken("i", "ccas2:aaa")) }
        server.enqueue(accept(onOpen = { it.send("""{"type":"statusSnapshot","sessions":[]}""") }))
        val got = socket(s).frames().firstN(2)
        assertEquals(listOf(WatchFrame.Connected, WatchFrame.Snapshot(emptyList())), got)
        val req = server.takeRequest()
        assertEquals("/ws", req.path)
        assertEquals("Bearer ccas2:aaa", req.getHeader("Authorization"))
        assertNull(req.getHeader("Origin"))
    }

    @Test fun framesParseAndUnknownIgnored() = runBlocking {
        val s = store().also { it.put(origin, DeviceToken("i", "ccas2:aaa")) }
        server.enqueue(
            accept(onOpen = {
                it.send("""{"type":"mystery"}""")
                it.send("""{"type":"status","sessionId":"s1","status":"w","phase":"working"}""")
                it.send("""{"type":"attention","kind":"needs_input","tag":"t","sessionId":"s1"}""")
            }),
        )
        val got = socket(s).frames().firstN(3)
        assertEquals(WatchFrame.Connected, got[0])
        assertEquals(WatchFrame.Status(SessionPhase("s1", "w", Phase.Working)), got[1])
        assertTrue(got[2] is WatchFrame.Attention)
    }

    @Test fun serverCloseReconnectsWithIncreasingDelays() = runBlocking {
        val s = store().also { it.put(origin, DeviceToken("i", "ccas2:aaa")) }
        repeat(3) { server.enqueue(accept(onOpen = { it.close(1013, "busy") })) }
        server.enqueue(accept())
        val got = socket(s).frames().firstN(7)
        assertEquals(
            listOf(WatchFrame.Reconnecting(1), WatchFrame.Reconnecting(2), WatchFrame.Reconnecting(3)),
            got.filterIsInstance<WatchFrame.Reconnecting>(),
        )
        assertEquals(listOf(1_000L, 2_000L, 4_000L), delays.take(3))
    }

    @Test fun backoffCapsAtSixtySeconds() = runBlocking {
        val s = store().also { it.put(origin, DeviceToken("i", "ccas2:aaa")) }
        repeat(9) { server.enqueue(accept(onOpen = { it.close(1013, null) })) }
        socket(s).frames().firstN(9 * 2)
        assertEquals(listOf(1, 2, 4, 8, 16, 32, 60, 60, 60).map { it * 1000L }, delays.take(9))
    }

    @Test fun close1008WithRevalidateTrueSignsOutAndStops() = runBlocking {
        val s = store().also { it.put(origin, DeviceToken("i", "ccas2:aaa")) }
        server.enqueue(accept(onOpen = { it.close(1008, null) }))
        server.enqueue(MockResponse().setResponseCode(401)) // /api/auth/me
        val got = withTimeout(10_000) { socket(s).frames().toList() }
        assertEquals(listOf(WatchFrame.Connected, WatchFrame.SignedOut), got)
        assertEquals(2, server.requestCount)
        assertTrue(s.lookup(origin) is com.viberpit.android.auth.TokenLookup.Absent)
    }

    @Test fun handshake403RevalidatesAndKeepsBackingOffWhenTokenStillValid() = runBlocking {
        val s = store().also { it.put(origin, DeviceToken("i", "ccas2:aaa")) }
        server.enqueue(MockResponse().setResponseCode(403))
        server.enqueue(MockResponse().setResponseCode(200)) // /api/auth/me: still valid
        server.enqueue(accept())
        val got = socket(s).frames().firstN(2)
        assertEquals(listOf(WatchFrame.Reconnecting(1), WatchFrame.Connected), got)
        assertEquals("/api/auth/me", server.let { it.takeRequest(); it.takeRequest().path })
        assertTrue(s.get(origin) != null)
    }

    @Test fun close1008WithRevalidateFalseKeepsReconnecting() = runBlocking {
        val s = store().also { it.put(origin, DeviceToken("i", "ccas2:aaa")) }
        server.enqueue(accept(onOpen = { it.close(1008, null) }))
        server.enqueue(MockResponse().setResponseCode(200))
        server.enqueue(accept())
        val got = socket(s).frames().firstN(3)
        assertEquals(listOf(WatchFrame.Connected, WatchFrame.Reconnecting(1), WatchFrame.Connected), got)
        assertTrue(s.get(origin) != null)
    }

    @Test fun missingTokenSignsOutWithoutAnyRequest() = runBlocking {
        val got = withTimeout(10_000) { socket(store()).frames().toList() }
        assertEquals(listOf(WatchFrame.SignedOut), got)
        assertEquals(0, server.requestCount)
    }

    @Test fun cleartextPublicOriginIsRefused() = runBlocking {
        val s = store().also { it.put("http://example.com", DeviceToken("i", "ccas2:aaa")) }
        val got = withTimeout(10_000) { socket(s, origin = "http://example.com").frames().toList() }
        assertTrue(got.isEmpty())
        assertEquals(0, server.requestCount)
    }

    @Test fun connectionLongerThanAMinuteResetsBackoff() = runBlocking {
        val s = store().also { it.put(origin, DeviceToken("i", "ccas2:aaa")) }
        var t = 0L
        server.enqueue(accept(onOpen = { it.close(1013, null) }))
        server.enqueue(accept(onOpen = { it.close(1013, null) }))
        server.enqueue(accept())
        // Each open "lasts" 61 s: the clock jumps on every read.
        val sock = socket(s, clock = { t.also { t += 61_000 } })
        val got = sock.frames().firstN(5)
        assertEquals(listOf(WatchFrame.Reconnecting(1), WatchFrame.Reconnecting(1)), got.filterIsInstance<WatchFrame.Reconnecting>())
    }

    @Test fun cancellingTheCollectorClosesTheSocket() = runBlocking {
        val s = store().also { it.put(origin, DeviceToken("i", "ccas2:aaa")) }
        val closed = CompletableDeferred<Unit>()
        server.enqueue(
            MockResponse().withWebSocketUpgrade(
                object : WebSocketListener() {
                    override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                        closed.complete(Unit)
                    }
                    override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                        closed.complete(Unit)
                    }
                },
            ),
        )
        socket(s).frames().first()
        withTimeout(10_000) { closed.await() }
    }

    @Test fun handshake403WithRevalidateTrueSignsOutAndStops() = runBlocking {
        val s = store().also { it.put(origin, DeviceToken("i", "ccas2:aaa")) }
        server.enqueue(MockResponse().setResponseCode(403))
        server.enqueue(MockResponse().setResponseCode(401))
        val got = withTimeout(10_000) { socket(s).frames().toList() }
        assertEquals(listOf(WatchFrame.SignedOut), got)
        assertEquals(2, server.requestCount)
    }

    @Test fun unavailableTokenNeitherConnectsNorSignsOutThenConnectsWhenPresent() = runBlocking {
        val key = TestTokenStores.softwareKey()
        val cipher = TestTokenStores.FlakyCipher(com.viberpit.android.auth.AesGcmTokenCipher { key })
        val s = com.viberpit.android.auth.DeviceTokenStore.create(File(tmp.root, "u.preferences_pb"), cipher)
        s.put(origin, DeviceToken("i", "ccas2:aaa"))
        cipher.failWith = java.security.GeneralSecurityException("keystore busy")
        server.enqueue(accept())
        val got = socket(s, onSleep = { cipher.failWith = null }).frames().firstN(2)
        assertEquals(listOf(WatchFrame.Reconnecting(1), WatchFrame.Connected), got)
        assertEquals(1, server.requestCount)
        assertEquals(listOf(1_000L), delays.take(1))
    }

    @Test fun lookupExceptionBacksOffInsteadOfEndingTheFlow() = runBlocking {
        val key = TestTokenStores.softwareKey()
        val cipher = TestTokenStores.FlakyCipher(com.viberpit.android.auth.AesGcmTokenCipher { key })
        val s = com.viberpit.android.auth.DeviceTokenStore.create(File(tmp.root, "x.preferences_pb"), cipher)
        s.put(origin, DeviceToken("i", "ccas2:aaa"))
        cipher.failWith = IllegalStateException("provider exploded")
        server.enqueue(accept())
        val got = socket(s, onSleep = { cipher.failWith = null }).frames().firstN(2)
        assertEquals(listOf(WatchFrame.Reconnecting(1), WatchFrame.Connected), got)
    }

    @Test fun jitterStaysWithinTwentyPercent() = runBlocking {
        for ((rnd, expected) in listOf(0.0 to 800L, 1.0 to 1_200L)) {
            delays.clear()
            val s = store().also { it.put(origin, DeviceToken("i", "ccas2:aaa")) }
            server.enqueue(accept(onOpen = { it.close(1013, null) }))
            socket(s, rnd = rnd).frames().firstN(2)
            assertEquals(listOf(expected), delays.take(1))
        }
    }

    @Test fun stalledCollectorOverflowsAndReconnects() = runBlocking {
        val s = store().also { it.put(origin, DeviceToken("i", "ccas2:aaa")) }
        server.enqueue(
            accept(onOpen = { ws -> repeat(3_000) { ws.send("""{"type":"status","sessionId":"s","status":"w","phase":"working"}""") } }),
        )
        val gate = CompletableDeferred<Unit>()
        var statuses = 0
        val releaser = kotlinx.coroutines.GlobalScope.launch {
            kotlinx.coroutines.delay(1_000)
            gate.complete(Unit)
        }
        val got = withTimeout(20_000) {
            socket(s).frames()
                .onEach {
                    if (it == WatchFrame.Connected) gate.await()
                    if (it is WatchFrame.Status) statuses++
                }
                .first { it is WatchFrame.Reconnecting }
        }
        releaser.cancel()
        assertEquals(WatchFrame.Reconnecting(1), got)
        assertTrue("bounded, got $statuses", statuses < 3_000)
    }
}
