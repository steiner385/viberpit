package com.viberpit.android.push

import com.viberpit.android.auth.DeviceToken
import com.viberpit.android.auth.DeviceTokenStore
import com.viberpit.android.auth.TestTokenStores
import com.viberpit.android.server.ServerStore
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.flow.first
import org.unifiedpush.android.connector.FailedReason
import kotlinx.coroutines.runBlocking
import okhttp3.OkHttpClient
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.util.UUID
import java.util.concurrent.TimeUnit

class PushRegistrarTest {
    @get:Rule val tmp = TemporaryFolder()

    private val vapid = "B" + "a".repeat(86)
    private val endpoint = "https://ntfy.example/upAbc?up=1"

    /** Fake connector: no Android, no distributor app. */
    private class FakeConnector(
        var installed: Boolean = true,
        var selects: Boolean = true,
        var rejectVapid: Boolean = false,
    ) : PushConnector {
        val registered = mutableListOf<Pair<String, String>>()
        val unregistered = mutableListOf<String>()
        override fun hasDistributor() = installed
        override suspend fun selectDistributor() = selects
        override fun register(instance: String, vapid: String) {
            if (rejectVapid) throw IllegalArgumentException("bad vapid")
            registered += instance to vapid
        }
        override fun unregister(instance: String) {
            unregistered += instance
        }
    }

    private lateinit var server: MockWebServer
    private lateinit var origin: String
    private val requests = mutableListOf<RecordedRequest>()

    // Per-route responses; tests tweak them.
    private var configBody = """{"engines":{},"nativeApp":{"apiLevel":1,"push":{"webpush":true,"actions":true}}}"""
    private var configCode = 200
    private var pushConfigBody = """{"vapidPublicKey":"$vapid","enabled":true}"""
    private var pushConfigCode = 200
    private var subscribeCode = 200
    private var deleteCode = 200

    @Before fun start() {
        server = MockWebServer()
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                synchronized(requests) { requests += request }
                val path = request.requestUrl!!.encodedPath
                return when {
                    request.method == "GET" && path == "/api/config" -> MockResponse().setResponseCode(configCode).setBody(configBody)
                    request.method == "GET" && path == "/api/push/config" -> MockResponse().setResponseCode(pushConfigCode).setBody(pushConfigBody)
                    request.method == "POST" && path == "/api/push/subscribe" -> MockResponse().setResponseCode(subscribeCode).setBody("""{"ok":true}""")
                    request.method == "DELETE" && path == "/api/push/subscribe" -> MockResponse().setResponseCode(deleteCode).setBody("""{"ok":true}""")
                    else -> MockResponse().setResponseCode(404)
                }
            }
        }
        server.start()
        origin = server.url("/").toString().trimEnd('/')
    }

    @After fun stop() = server.shutdown()

    private val client = OkHttpClient.Builder().callTimeout(5, TimeUnit.SECONDS).followRedirects(false).build()

    private fun tokens() = TestTokenStores.create(File(tmp.root, "t-${UUID.randomUUID()}.preferences_pb"))

    private fun records() = PushRecordStore.create(File(tmp.root, "p-${UUID.randomUUID()}.preferences_pb"))

    private fun signedIn(store: DeviceTokenStore = tokens()) = store.also {
        runBlocking { it.put(origin, DeviceToken("tok-1", "ccas2:secret")) }
    }

    private fun recorded(method: String, path: String) = synchronized(requests) {
        requests.filter { it.method == method && it.requestUrl!!.encodedPath == path }
    }

    @Test fun registrationPostsTheSubscribeBodyWithTheDeviceToken() = runBlocking {
        val connector = FakeConnector()
        val records = records()
        val registrar = PushRegistrar(signedIn(), records, connector, client)

        registrar.register(origin)
        assertEquals(listOf(origin to vapid), connector.registered)
        // Both reads carried the device token.
        for (r in recorded("GET", "/api/config") + recorded("GET", "/api/push/config")) {
            assertEquals("Bearer ccas2:secret", r.getHeader("Authorization"))
        }

        val state = registrar.onNewEndpoint(origin, endpoint, "BPubKey", "authSecret")
        assertEquals(PushState.Active, state)
        val post = recorded("POST", "/api/push/subscribe").single()
        assertEquals("Bearer ccas2:secret", post.getHeader("Authorization"))
        val body = JSONObject(post.body.readUtf8())
        assertEquals(endpoint, body.getString("endpoint"))
        assertEquals("BPubKey", body.getJSONObject("keys").getString("p256dh"))
        assertEquals("authSecret", body.getJSONObject("keys").getString("auth"))
        assertEquals(PushRecord(endpoint, PushState.Active), records.get(origin))
        assertEquals(PushState.Active, records.state(origin).first())
    }

    @Test fun noDistributorMakesNoServerCall() = runBlocking {
        val connector = FakeConnector(installed = false)
        val records = records()
        val state = PushRegistrar(signedIn(), records, connector, client).register(origin)
        assertEquals(PushState.NoDistributor, state)
        assertEquals(PushState.NoDistributor, records.get(origin)?.state)
        assertEquals(0, server.requestCount)
        assertTrue(connector.registered.isEmpty())
    }

    @Test fun declinedDistributorPickerIsAnErrorNotNoDistributor() = runBlocking {
        // One is installed, so "install ntfy" would be wrong copy.
        val connector = FakeConnector(selects = false)
        val state = PushRegistrar(signedIn(), records(), connector, client).register(origin)
        assertEquals(PushState.Error(PushRegistrar.NO_PICK), state)
        assertTrue(connector.registered.isEmpty())
    }

    @Test fun serverWithoutWebPushIsServerHasNoPush() = runBlocking {
        configBody = """{"engines":{},"nativeApp":{"apiLevel":1,"push":{"webpush":false,"actions":true}}}"""
        val connector = FakeConnector()
        val state = PushRegistrar(signedIn(), records(), connector, client).register(origin)
        assertEquals(PushState.ServerHasNoPush, state)
        assertTrue(connector.registered.isEmpty())
        assertTrue(recorded("GET", "/api/push/config").isEmpty())
    }

    @Test fun serverWithoutAVapidKeyIsServerHasNoPush() = runBlocking {
        pushConfigBody = """{"vapidPublicKey":null,"enabled":true}"""
        val connector = FakeConnector()
        assertEquals(PushState.ServerHasNoPush, PushRegistrar(signedIn(), records(), connector, client).register(origin))
        assertTrue(connector.registered.isEmpty())
    }

    @Test fun serverPredatingNativePushIsServerHasNoPush() = runBlocking {
        configBody = """{"engines":{}}"""
        assertEquals(PushState.ServerHasNoPush, PushRegistrar(signedIn(), records(), FakeConnector(), client).register(origin))
    }

    @Test fun noDeviceTokenNeedsSignInWithoutCallingTheServer() = runBlocking {
        val state = PushRegistrar(tokens(), records(), FakeConnector(), client).register(origin)
        assertEquals(PushState.NeedsSignIn, state)
        assertEquals(0, server.requestCount)
    }

    @Test fun a401OnRegisterClearsTheTokenAndNeedsSignIn() = runBlocking {
        configCode = 401
        val tokens = signedIn()
        val connector = FakeConnector()
        val records = records()
        assertEquals(PushState.NeedsSignIn, PushRegistrar(tokens, records, connector, client).register(origin))
        assertNull(tokens.get(origin))
        assertEquals(PushState.NeedsSignIn, records.get(origin)?.state)
        assertTrue(connector.registered.isEmpty())
    }

    @Test fun a401OnSubscribeClearsTheTokenAndTheLocalRegistration() = runBlocking {
        subscribeCode = 401
        val tokens = signedIn()
        val connector = FakeConnector()
        val records = records()
        val registrar = PushRegistrar(tokens, records, connector, client)
        registrar.register(origin)
        assertEquals(PushState.NeedsSignIn, registrar.onNewEndpoint(origin, endpoint, "k", "a"))
        assertNull(tokens.get(origin))
        assertEquals(listOf(origin), connector.unregistered)
        assertEquals(PushRecord(null, PushState.NeedsSignIn), records.get(origin))
    }

    @Test fun endpointOwnedByAnotherIdentityIsAnError() = runBlocking {
        subscribeCode = 409
        val state = PushRegistrar(signedIn(), records(), FakeConnector(), client).onNewEndpoint(origin, endpoint, "k", "a")
        assertTrue(state is PushState.Error)
    }

    @Test fun endpointWithoutWebPushKeysIsAnErrorAndNotPosted() = runBlocking {
        val state = PushRegistrar(signedIn(), records(), FakeConnector(), client).onNewEndpoint(origin, endpoint, null, null)
        assertTrue(state is PushState.Error)
        assertTrue(recorded("POST", "/api/push/subscribe").isEmpty())
    }

    @Test fun invalidVapidKeyIsAnError() = runBlocking {
        val state = PushRegistrar(signedIn(), records(), FakeConnector(rejectVapid = true), client).register(origin)
        assertTrue(state is PushState.Error)
    }

    @Test fun aChangedEndpointDeletesThePreviousOne() = runBlocking {
        val registrar = PushRegistrar(signedIn(), records(), FakeConnector(), client)
        registrar.onNewEndpoint(origin, endpoint, "k", "a")
        registrar.onNewEndpoint(origin, "https://ntfy.example/upNew", "k2", "a2")
        val delete = recorded("DELETE", "/api/push/subscribe").single()
        assertEquals(endpoint, delete.requestUrl!!.queryParameter("endpoint"))
    }

    @Test fun distributorDroppingUsDeletesTheServerRow() = runBlocking {
        val connector = FakeConnector()
        val records = records()
        val registrar = PushRegistrar(signedIn(), records, connector, client)
        registrar.onNewEndpoint(origin, endpoint, "k", "a")
        connector.installed = false
        registrar.onUnregistered(origin)
        assertEquals(endpoint, recorded("DELETE", "/api/push/subscribe").single().requestUrl!!.queryParameter("endpoint"))
        assertEquals(PushRecord(null, PushState.NoDistributor), records.get(origin))
    }

    @Test fun removingAServerUnregistersAndDeletes() = runBlocking {
        val tokens = signedIn()
        val connector = FakeConnector()
        val records = records()
        val registrar = PushRegistrar(tokens, records, connector, client)
        val servers = ServerStore.create(File(tmp.root, "s-${UUID.randomUUID()}.preferences_pb"), tokens, registrar::unregister)
        servers.add(origin, "Mine")
        registrar.register(origin)
        registrar.onNewEndpoint(origin, endpoint, "k", "a")

        servers.remove(origin)

        val delete = recorded("DELETE", "/api/push/subscribe").single()
        assertEquals(endpoint, delete.requestUrl!!.queryParameter("endpoint"))
        // The DELETE went out before the token was forgotten.
        assertEquals("Bearer ccas2:secret", delete.getHeader("Authorization"))
        assertEquals(listOf(origin), connector.unregistered)
        assertNull(records.get(origin))
        assertNull(tokens.get(origin))
    }

    @Test fun removalStillForgetsLocallyWhenTheServerIsUnreachable() = runBlocking {
        val tokens = signedIn()
        val connector = FakeConnector()
        val records = records()
        val registrar = PushRegistrar(tokens, records, connector, client)
        registrar.onNewEndpoint(origin, endpoint, "k", "a")
        server.shutdown()
        registrar.unregister(origin)
        assertEquals(listOf(origin), connector.unregistered)
        assertNull(records.get(origin))
    }

    @Test fun notificationPromptIsClaimedOnce() = runBlocking {
        val records = records()
        assertTrue(records.claimNotificationPrompt())
        assertEquals(false, records.claimNotificationPrompt())
    }

    // --- review fixes ---

    private suspend fun activeRecord(records: PushRecordStore) = records.put(origin, PushRecord(endpoint, PushState.Active))

    @Test fun aTokenClearedElsewhereResetsAnActiveRegistration() = runBlocking {
        // Revalidate's 401 clears the token outside the registrar; the next register() must not leave Active behind.
        val tokens = signedIn()
        val connector = FakeConnector()
        val records = records()
        activeRecord(records)
        tokens.clear(origin)
        assertEquals(PushState.NeedsSignIn, PushRegistrar(tokens, records, connector, client).register(origin))
        assertEquals(PushRecord(null, PushState.NeedsSignIn), records.get(origin))
        assertEquals(listOf(origin), connector.unregistered)
        assertEquals(0, server.requestCount)
    }

    @Test fun noTokenAndNoRecordWritesNothing() = runBlocking {
        // First run, before the handshake mints a token: no "sign in" banner flash, no stray record.
        val records = records()
        assertEquals(PushState.NeedsSignIn, PushRegistrar(tokens(), records, FakeConnector(), client).register(origin))
        assertNull(records.get(origin))
    }

    @Test fun aNetworkBlipKeepsAnActiveRegistration() = runBlocking {
        val records = records()
        activeRecord(records)
        val registrar = PushRegistrar(signedIn(), records, FakeConnector(), client)
        server.shutdown()
        assertEquals(PushState.Active, registrar.register(origin))
        assertEquals(PushState.Active, registrar.onNewEndpoint(origin, endpoint, "k", "a"))
        assertEquals(PushRecord(endpoint, PushState.Active), records.get(origin))
    }

    @Test fun aServerErrorKeepsAnActiveRegistration() = runBlocking {
        configCode = 503
        val records = records()
        activeRecord(records)
        assertEquals(PushState.Active, PushRegistrar(signedIn(), records, FakeConnector(), client).register(origin))
        assertEquals(PushRecord(endpoint, PushState.Active), records.get(origin))
    }

    @Test fun aNetworkBlipWithoutARegistrationIsStillAnError() = runBlocking {
        val registrar = PushRegistrar(signedIn(), records(), FakeConnector(), client)
        server.shutdown()
        assertTrue(registrar.register(origin) is PushState.Error)
    }

    @Test fun concurrentStateWritesNeverDropANewEndpoint() = runBlocking {
        repeat(20) {
            val records = records()
            val registrar = PushRegistrar(signedIn(), records, FakeConnector(), client)
            coroutineScope {
                val failures = (1..10).map { async(Dispatchers.Default) { registrar.onRegistrationFailed(origin, FailedReason.NETWORK) } }
                val post = async(Dispatchers.Default) { registrar.onNewEndpoint(origin, endpoint, "k", "a") }
                (failures + post).awaitAll()
            }
            assertEquals(endpoint, records.get(origin)?.endpoint)
        }
    }

    @Test fun callbacksForARemovedServerWriteNothing() = runBlocking {
        // UnifiedPush.unregister deletes the connector token first, so the distributor's late UNREGISTERED
        // is dropped by the connector; a callback already queued must still not resurrect the record.
        val connector = FakeConnector()
        val records = records()
        val registrar = PushRegistrar(tokens(), records, connector, client)
        registrar.onUnregistered(origin)
        registrar.onRegistrationFailed(origin, FailedReason.INTERNAL_ERROR)
        registrar.onNewEndpoint(origin, endpoint, "k", "a")
        assertNull(records.get(origin))
        assertEquals(0, server.requestCount)
        assertEquals(listOf(origin), connector.unregistered) // the stray endpoint is released
    }

    @Test fun aLateUnregisteredNeverOverwritesNeedsSignIn() = runBlocking {
        val tokens = signedIn()
        val records = records()
        val registrar = PushRegistrar(tokens, records, FakeConnector(installed = false), client)
        records.put(origin, PushRecord(null, PushState.NeedsSignIn))
        tokens.clear(origin)
        registrar.onUnregistered(origin)
        registrar.onRegistrationFailed(origin, FailedReason.NETWORK)
        assertEquals(PushRecord(null, PushState.NeedsSignIn), records.get(origin))
    }

    @Test fun updateIsAtomicReadModifyWrite() = runBlocking {
        val records = records()
        records.update(origin) { PushRecord(endpoint, PushState.Active) }
        records.update(origin) { old -> PushRecord(old?.endpoint, PushState.NoDistributor) }
        assertEquals(PushRecord(endpoint, PushState.NoDistributor), records.get(origin))
    }

    @Test fun anUnreadableTokenNeverCallsTheServerOrClearsIt() = runBlocking {
        val key = TestTokenStores.softwareKey()
        val cipher = TestTokenStores.FlakyCipher(com.viberpit.android.auth.AesGcmTokenCipher { key })
        val tokens = DeviceTokenStore.create(File(tmp.root, "t-${UUID.randomUUID()}.preferences_pb"), cipher)
        tokens.put(origin, DeviceToken("tok-1", "ccas2:secret"))
        cipher.failWith = java.security.KeyStoreException("busy")
        val registrar = PushRegistrar(tokens, records(), FakeConnector(), client)
        assertTrue(registrar.register(origin) is PushState.Error)
        assertTrue(registrar.onNewEndpoint(origin, endpoint, "k", "a") is PushState.Error)
        assertEquals(0, server.requestCount)
        cipher.failWith = null
        assertEquals(DeviceToken("tok-1", "ccas2:secret"), tokens.get(origin))
    }

    private fun flakyTokens(): Pair<DeviceTokenStore, TestTokenStores.FlakyCipher> {
        val key = TestTokenStores.softwareKey()
        val cipher = TestTokenStores.FlakyCipher(com.viberpit.android.auth.AesGcmTokenCipher { key })
        val tokens = DeviceTokenStore.create(File(tmp.root, "t-${UUID.randomUUID()}.preferences_pb"), cipher)
        runBlocking { tokens.put(origin, DeviceToken("tok-1", "ccas2:secret")) }
        return tokens to cipher
    }

    @Test fun onUnregisteredWithAnUnreadableTokenNeverClearsIt() = runBlocking {
        val (tokens, cipher) = flakyTokens()
        val records = records()
        activeRecord(records)
        cipher.failWith = java.security.KeyStoreException("busy")
        PushRegistrar(tokens, records, FakeConnector(), client).onUnregistered(origin)
        assertEquals(0, server.requestCount)
        assertEquals(PushRecord(endpoint, PushState.Active), records.get(origin))
        cipher.failWith = null
        assertEquals(DeviceToken("tok-1", "ccas2:secret"), tokens.get(origin))
    }

    @Test fun noPathSendsARequestWithoutTheBearer() = runBlocking {
        // unregister (server removal) with an unreadable token: no unauthenticated DELETE, local cleanup still runs.
        val (tokens, cipher) = flakyTokens()
        val records = records()
        activeRecord(records)
        val connector = FakeConnector()
        cipher.failWith = java.security.KeyStoreException("busy")
        PushRegistrar(tokens, records, connector, client).unregister(origin)
        assertEquals(0, server.requestCount)
        assertEquals(listOf(origin), connector.unregistered)
        assertNull(records.get(origin))
        cipher.failWith = null
        assertEquals(DeviceToken("tok-1", "ccas2:secret"), tokens.get(origin))
    }
}
