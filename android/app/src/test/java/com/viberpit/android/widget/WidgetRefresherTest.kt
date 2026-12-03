package com.viberpit.android.widget

import com.viberpit.android.auth.AesGcmTokenCipher
import com.viberpit.android.auth.DeviceToken
import com.viberpit.android.auth.DeviceTokenStore
import com.viberpit.android.auth.TestTokenStores
import com.viberpit.android.auth.TokenLookup
import com.viberpit.android.server.ServerStore
import kotlinx.coroutines.runBlocking
import okhttp3.OkHttpClient
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.security.KeyStoreException
import java.util.UUID
import java.util.concurrent.TimeUnit

class WidgetRefresherTest {
    @get:Rule val tmp = TemporaryFolder()

    private lateinit var server: MockWebServer
    private lateinit var origin: String
    private val requests = mutableListOf<RecordedRequest>()

    private var configCode = 200
    private var configBody = """{"engines":{},"nativeApp":{"apiLevel":1,"attention":true}}"""
    private var attentionCode = 200
    private var attentionBody = """{"needsYou":1,"working":2,"waiting":3,"onlyNeedsYouSessionId":"s-1"}"""
    private var attentionDelayMs = 0L

    private val cipher = TestTokenStores.FlakyCipher(TestTokenStores.softwareKey().let { k -> AesGcmTokenCipher { k } })
    private lateinit var tokens: DeviceTokenStore
    private lateinit var servers: ServerStore
    private var last: WidgetState = WidgetState.NoServer
    private val now = 1_700_000_000_000L

    @Before fun start() {
        server = MockWebServer()
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                synchronized(requests) { requests += request }
                return when (request.requestUrl!!.encodedPath) {
                    "/api/config" -> MockResponse().setResponseCode(configCode).setBody(configBody)
                    "/api/sessions/attention" -> MockResponse().setResponseCode(attentionCode).setBody(attentionBody)
                        .setHeadersDelay(attentionDelayMs, TimeUnit.MILLISECONDS)
                    else -> MockResponse().setResponseCode(404)
                }
            }
        }
        server.start()
        origin = server.url("/").toString().trimEnd('/')
        tokens = DeviceTokenStore.create(File(tmp.root, "t-${UUID.randomUUID()}.preferences_pb"), cipher)
        servers = ServerStore.create(File(tmp.root, "s-${UUID.randomUUID()}.preferences_pb"), tokens)
    }

    @After fun stop() {
        server.shutdown()
        // Review Focus 4: no request ever leaves without the device token.
        synchronized(requests) {
            requests.forEach { assertEquals("Bearer ccas2:secret", it.getHeader("Authorization")) }
        }
    }

    private fun signIn(o: String = origin) = runBlocking {
        servers.add(o, "Test")
        servers.setActive(o)
        tokens.put(o, DeviceToken("dev1", "ccas2:secret"))
    }

    private fun refresher(client: OkHttpClient = WidgetRefresher.defaultClient) =
        WidgetRefresher(servers = servers, tokens = tokens, last = { last }, client = client, clock = { now })

    private fun refresh(client: OkHttpClient = WidgetRefresher.defaultClient) = runBlocking { refresher(client).refresh() }

    private fun attentionRequests() = synchronized(requests) { requests.count { it.requestUrl!!.encodedPath == "/api/sessions/attention" } }

    private fun lastCounts(o: String = origin) =
        WidgetState.Counts(o, WidgetState.host(o), WidgetCounts(4, 0, 0, null), 1_000L, stale = false)

    @Test fun `no active server is NoServer, and nothing is sent`() {
        assertEquals(WidgetState.NoServer, refresh())
        assertEquals(0, requests.size)
    }

    @Test fun `counts from the server's summary`() {
        signIn()
        assertEquals(
            WidgetState.Counts(origin, WidgetState.host(origin), WidgetCounts(1, 2, 3, "s-1"), now, stale = false),
            refresh(),
        )
        assertEquals(listOf("/api/config", "/api/sessions/attention"), requests.map { it.requestUrl!!.encodedPath })
        assertEquals("GET", requests[1].method)
    }

    @Test fun `exactly one attention request per refresh`() {
        signIn()
        refresh()
        assertEquals(1, attentionRequests())
        refresh()
        assertEquals(2, attentionRequests())
    }

    @Test fun `no token is SignIn, and nothing is sent`() {
        runBlocking {
            servers.add(origin, "Test")
            servers.setActive(origin)
        }
        assertEquals(WidgetState.SignIn(origin), refresh())
        assertEquals(0, requests.size)
    }

    @Test fun `an unreadable token keeps the last counts stale, sends nothing and keeps the token`() {
        signIn()
        last = lastCounts()
        cipher.failWith = KeyStoreException("busy")
        assertEquals(lastCounts().copy(stale = true), refresh())
        assertEquals(0, requests.size)
        cipher.failWith = null
        assertTrue(runBlocking { tokens.lookup(origin) } is TokenLookup.Present)
    }

    @Test fun `a revoked token (authenticated 401 on the summary) is SignIn and clears the token`() {
        signIn()
        attentionCode = 401
        assertEquals(WidgetState.SignIn(origin), refresh())
        assertEquals(TokenLookup.Absent, runBlocking { tokens.lookup(origin) })
    }

    @Test fun `a revoked token (authenticated 401 on the config) is SignIn and clears the token`() {
        signIn()
        configCode = 401
        assertEquals(WidgetState.SignIn(origin), refresh())
        assertEquals(TokenLookup.Absent, runBlocking { tokens.lookup(origin) })
        assertEquals(0, attentionRequests())
    }

    @Test fun `a server without nativeApp attention is ServerTooOld and is not asked for the summary`() {
        signIn()
        configBody = """{"engines":{},"nativeApp":{"apiLevel":1,"voiceWatch":true}}"""
        assertEquals(WidgetState.ServerTooOld(origin), refresh())
        configBody = """{"engines":{}}"""
        assertEquals(WidgetState.ServerTooOld(origin), refresh())
        assertEquals(0, attentionRequests())
    }

    @Test fun `a 403 or 404 on the summary is ServerTooOld and keeps the token`() {
        signIn()
        for (code in listOf(403, 404)) {
            attentionCode = code
            assertEquals(WidgetState.ServerTooOld(origin), refresh())
        }
        assertTrue(runBlocking { tokens.lookup(origin) } is TokenLookup.Present)
    }

    @Test fun `a 5xx keeps the last counts, stale`() {
        signIn()
        last = lastCounts()
        attentionCode = 503
        assertEquals(lastCounts().copy(stale = true), refresh())
        assertTrue(runBlocking { tokens.lookup(origin) } is TokenLookup.Present)
    }

    @Test fun `a config failure keeps the last counts, stale`() {
        signIn()
        last = lastCounts()
        configCode = 502
        assertEquals(lastCounts().copy(stale = true), refresh())
        assertEquals(0, attentionRequests())
    }

    @Test fun `an unparseable summary keeps the last counts, stale`() {
        signIn()
        last = lastCounts()
        attentionBody = """{"needsYou":-1,"working":0,"waiting":0}"""
        assertEquals(lastCounts().copy(stale = true), refresh())
    }

    @Test fun `an unreachable server keeps the last counts, stale`() {
        signIn()
        last = lastCounts()
        server.shutdown()
        assertEquals(lastCounts().copy(stale = true), refresh())
    }

    @Test fun `a timeout keeps the last counts, stale, after exactly one attempt`() {
        signIn()
        last = lastCounts()
        attentionDelayMs = 2_000
        val quick = WidgetRefresher.defaultClient.newBuilder().callTimeout(300, TimeUnit.MILLISECONDS).build()
        assertEquals(lastCounts().copy(stale = true), refresh(quick))
        assertEquals(1, attentionRequests())
    }

    @Test fun `the summary call times out after 10 s`() {
        assertEquals(10_000L, WidgetRefresher.ATTENTION_TIMEOUT_MS)
        assertEquals(10_000, WidgetRefresher.defaultClient.callTimeoutMillis)
        assertEquals(false, WidgetRefresher.defaultClient.followRedirects)
    }

    @Test fun `a failure with no earlier counts is NoCounts`() {
        signIn()
        attentionCode = 500
        assertEquals(WidgetState.NoCounts(origin), refresh())
    }

    @Test fun `a transient failure keeps the same origin's SignIn or ServerTooOld`() {
        signIn()
        attentionCode = 500
        for (previous in listOf(WidgetState.SignIn(origin), WidgetState.ServerTooOld(origin))) {
            last = previous
            assertEquals(previous, refresh())
        }
        last = WidgetState.ServerTooOld("https://other.example.ts.net")
        assertEquals(WidgetState.NoCounts(origin), refresh())
    }

    @Test fun `another origin's last counts are never reused`() {
        signIn()
        last = lastCounts("https://other.example.ts.net")
        attentionCode = 500
        assertEquals(WidgetState.NoCounts(origin), refresh())
        cipher.failWith = KeyStoreException("busy")
        assertEquals(WidgetState.NoCounts(origin), refresh())
        cipher.failWith = null
    }
}
