package com.viberpit.android.auth

import androidx.datastore.preferences.core.edit
import kotlinx.coroutines.runBlocking
import okhttp3.Request
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.SocketPolicy
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.After
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.util.UUID

class DeviceAuthTest {
    @get:Rule val tmp = TemporaryFolder()

    private val a = "https://a.example"
    private val b = "http://100.64.0.5:8787"

    private fun store() = TestTokenStores.create(File(tmp.root, "t-${UUID.randomUUID()}.preferences_pb"))

    private fun req(url: String) = Request.Builder().url(url).build()

    @Test fun addsBearerHeaderForTheOriginsToken() = runBlocking {
        val store = store()
        store.put(a, DeviceToken("id-a", "ccas2:aaa"))
        val out = DeviceAuth(store).authorize(a, req("$a/api/needs-you"))
        assertEquals("Bearer ccas2:aaa", out.header("Authorization"))
    }

    @Test fun noTokenLeavesRequestUnchanged() = runBlocking {
        val out = DeviceAuth(store()).authorize(a, req("$a/api/x"))
        assertNull(out.header("Authorization"))
    }

    @Test fun neverAttachesATokenToAnotherOrigin() = runBlocking {
        val store = store()
        store.put(a, DeviceToken("id-a", "ccas2:aaa"))
        val auth = DeviceAuth(store)
        assertNull(auth.authorize(a, req("https://evil.example/api/x")).header("Authorization"))
        assertNull(auth.authorize(a, req("https://a.example:8443/api/x")).header("Authorization"))
        assertNull(auth.authorize(a, req("http://a.example/api/x")).header("Authorization"))
    }

    @Test fun replacesAnyCallerSuppliedAuthorization() = runBlocking {
        val store = store()
        store.put(a, DeviceToken("id-a", "ccas2:aaa"))
        val r = Request.Builder().url("$a/api/x").header("Authorization", "Bearer other").build()
        assertEquals(listOf("Bearer ccas2:aaa"), DeviceAuth(store).authorize(a, r).headers("Authorization"))
    }

    @Test fun onUnauthorizedClearsOnlyThatOrigin() = runBlocking {
        val store = store()
        store.put(a, DeviceToken("id-a", "ccas2:aaa"))
        store.put(b, DeviceToken("id-b", "ccas2:bbb"))
        DeviceAuth(store).onUnauthorized(a, DeviceToken("id-a", "ccas2:aaa"))
        assertNull(store.get(a))
        assertEquals(DeviceToken("id-b", "ccas2:bbb"), store.get(b))
    }

    @Test fun aLate401ForAnOldTokenKeepsTheFreshOne() = runBlocking {
        val store = store()
        store.put(a, DeviceToken("id-old", "ccas2:old"))
        val auth = DeviceAuth(store)
        val sent = auth.authorized(a, req("$a/api/x"))!!
        assertEquals(DeviceToken("id-old", "ccas2:old"), sent.token)
        assertEquals("Bearer ccas2:old", sent.request.header("Authorization"))
        // A sign-in mints a fresh token while that request is in flight; then its 401 lands.
        store.put(a, DeviceToken("id-new", "ccas2:new"))
        auth.onUnauthorized(a, sent.token)
        assertEquals(DeviceToken("id-new", "ccas2:new"), store.get(a))
    }

    @Test fun authorizedIsNullWithoutAToken() = runBlocking {
        val store = store()
        assertNull(DeviceAuth(store).authorized(a, req("$a/api/x")))
        store.put(a, DeviceToken("id-a", "ccas2:aaa"))
        assertNull(DeviceAuth(store).authorized(a, req("https://evil.example/api/x")))
    }

    private val web = MockWebServer()

    @After fun stopServer() = web.shutdown()

    private fun webOrigin() = web.url("/").toString().trimEnd('/')

    private suspend fun revalidateWith(response: MockResponse): DeviceTokenStore {
        web.enqueue(response)
        val origin = webOrigin()
        val store = store()
        store.put(origin, DeviceToken("id-w", "ccas2:www"))
        assertEquals(response.status.contains(" 401 "), DeviceAuth(store).revalidate(origin))
        return store
    }

    @Test fun revalidateClearsARevokedToken() = runBlocking {
        val store = revalidateWith(MockResponse().setResponseCode(401))
        val sent = web.takeRequest()
        assertEquals("/api/auth/me", sent.path)
        assertEquals("Bearer ccas2:www", sent.getHeader("Authorization"))
        assertNull(store.get(webOrigin()))
    }

    @Test fun revalidateKeepsTheTokenOnSuccessAndOnNon401Failures() = runBlocking {
        for (response in listOf(
            MockResponse().setResponseCode(200).setBody("{}"),
            MockResponse().setResponseCode(503),
            MockResponse().setResponseCode(403),
            MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AT_START),
        )) {
            val store = revalidateWith(response)
            assertEquals(DeviceToken("id-w", "ccas2:www"), store.get(webOrigin()))
        }
    }

    @Test fun revalidateWithoutATokenMakesNoRequest() = runBlocking {
        assertFalse(DeviceAuth(store()).revalidate(webOrigin()))
        assertEquals(0, web.requestCount)
    }

    @Test fun revalidateNeverFollowsARedirect() = runBlocking {
        val store = revalidateWith(MockResponse().setResponseCode(302).setHeader("Location", "https://evil.example/"))
        assertEquals(1, web.requestCount)
        assertEquals(DeviceToken("id-w", "ccas2:www"), store.get(webOrigin()))
    }

    @Test fun revalidateNeverThrowsWhenStorageFails() = runBlocking {
        val broken = object : TokenCipher {
            override fun encrypt(plain: ByteArray, aad: ByteArray): ByteArray = plain
            override fun decrypt(blob: ByteArray, aad: ByteArray): ByteArray = throw java.security.ProviderException("vendor")
        }
        val store = DeviceTokenStore.create(File(tmp.root, "b-${UUID.randomUUID()}.preferences_pb"), broken)
        store.put(webOrigin(), DeviceToken("id-w", "ccas2:www"))
        DeviceAuth(store).revalidate(webOrigin()) // must not throw
        assertEquals(0, web.requestCount)
    }

    @Test fun revalidateSurvivesAKeystoreThatCannotEvenEncrypt() = runBlocking {
        val broken = object : TokenCipher {
            override fun encrypt(plain: ByteArray, aad: ByteArray): ByteArray = throw java.security.ProviderException("x")
            override fun decrypt(blob: ByteArray, aad: ByteArray): ByteArray = throw IllegalStateException("keystore load")
        }
        val store = DeviceTokenStore.create(File(tmp.root, "c-${UUID.randomUUID()}.preferences_pb"), broken)
        store.dataStore.edit { it[androidx.datastore.preferences.core.stringPreferencesKey(DeviceTokenStore.keyFor(webOrigin()))] = "AAAAAAAAAAAAAAAAAAAAAAAA" }
        DeviceAuth(store).revalidate(webOrigin())
        assertEquals(0, web.requestCount)
    }
}
