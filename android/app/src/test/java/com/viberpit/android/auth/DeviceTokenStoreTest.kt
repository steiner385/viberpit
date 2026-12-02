package com.viberpit.android.auth

import android.content.Context
import androidx.datastore.preferences.core.edit
import androidx.datastore.preferences.core.stringPreferencesKey
import androidx.test.core.app.ApplicationProvider
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import java.io.File
import java.util.UUID

@RunWith(RobolectricTestRunner::class)
class DeviceTokenStoreTest {
    private val a = "https://a.example"
    private val b = "http://100.64.0.5:8787"

    private fun newFile(): File {
        val context = ApplicationProvider.getApplicationContext<Context>()
        return File(context.cacheDir, "tokens-${UUID.randomUUID()}.preferences_pb")
    }

    @Test fun putGetClearRoundTrip() = runBlocking {
        val store = TestTokenStores.create(newFile())
        assertNull(store.get(a))
        store.put(a, DeviceToken("id-a", "ccas2:aaa"))
        assertEquals(DeviceToken("id-a", "ccas2:aaa"), store.get(a))
        store.put(a, DeviceToken("id-a2", "ccas2:aaa2"))
        assertEquals(DeviceToken("id-a2", "ccas2:aaa2"), store.get(a))
        store.clear(a)
        assertNull(store.get(a))
    }

    @Test fun originsDoNotLeakIntoEachOther() = runBlocking {
        val store = TestTokenStores.create(newFile())
        store.put(a, DeviceToken("id-a", "ccas2:aaa"))
        assertNull(store.get(b))
        assertNull(store.get("https://a.example:8443"))
        store.put(b, DeviceToken("id-b", "ccas2:bbb"))
        store.clear(a)
        assertNull(store.get(a))
        assertEquals(DeviceToken("id-b", "ccas2:bbb"), store.get(b))
    }

    @Test fun tokenIsNeverStoredInPlaintext() = runBlocking {
        val file = newFile()
        val store = TestTokenStores.create(file)
        store.put(a, DeviceToken("id-a", "ccas2:SECRET-VALUE"))
        val raw = file.readBytes().toString(Charsets.ISO_8859_1)
        assertFalse(raw.contains("SECRET-VALUE"))
        assertTrue(file.length() > 0)
    }

    @Test fun ciphertextMovedToAnotherOriginDoesNotDecrypt() = runBlocking {
        // The origin is GCM associated data: a blob copied under another origin's key fails auth.
        val store = TestTokenStores.create(newFile())
        store.put(a, DeviceToken("id-a", "ccas2:aaa"))
        val prefs = store.dataStore.data.first()
        val blob = prefs[stringPreferencesKey(DeviceTokenStore.keyFor(a))]!!
        store.dataStore.edit { it[stringPreferencesKey(DeviceTokenStore.keyFor(b))] = blob }
        assertNull(store.get(b))
        assertEquals(DeviceToken("id-a", "ccas2:aaa"), store.get(a))
    }

    @Test fun undecryptableEntryReadsAsAbsentAndIsDropped() = runBlocking {
        // A lost/rotated Keystore key must look like "no token" so the web handshake re-mints.
        var key = TestTokenStores.softwareKey()
        // One DataStore per file per process, so swap the key under the same store.
        val store = DeviceTokenStore.create(newFile(), AesGcmTokenCipher { key })
        store.put(a, DeviceToken("id-a", "ccas2:aaa"))
        key = TestTokenStores.softwareKey()
        assertNull(store.get(a))
        assertNull(store.dataStore.data.first()[stringPreferencesKey(DeviceTokenStore.keyFor(a))])
    }

    @Test fun toStringNeverPrintsTheToken() {
        assertFalse(DeviceToken("id-a", "ccas2:SECRET").toString().contains("SECRET"))
    }

    /** Wraps a working cipher; `failWith` makes decrypt throw until cleared. */
    private class FlakyCipher(private val real: TokenCipher) : TokenCipher {
        var failWith: Exception? = null
        override fun encrypt(plain: ByteArray, aad: ByteArray) = real.encrypt(plain, aad)
        override fun decrypt(blob: ByteArray, aad: ByteArray): ByteArray {
            failWith?.let { throw it }
            return real.decrypt(blob, aad)
        }
    }

    @Test fun transientKeystoreFailureReadsAsAbsentButKeepsTheToken() = runBlocking {
        val key = TestTokenStores.softwareKey()
        val cipher = FlakyCipher(AesGcmTokenCipher { key })
        val store = DeviceTokenStore.create(newFile(), cipher)
        store.put(a, DeviceToken("id-a", "ccas2:aaa"))
        for (transient in listOf(java.security.KeyStoreException("busy"), java.security.ProviderException("vendor"))) {
            cipher.failWith = transient
            assertNull(store.get(a))
            cipher.failWith = null
            assertEquals(DeviceToken("id-a", "ccas2:aaa"), store.get(a))
        }
    }

    @Test fun corruptEntryIsDropped() = runBlocking {
        val store = TestTokenStores.create(newFile())
        store.dataStore.edit { it[stringPreferencesKey(DeviceTokenStore.keyFor(a))] = "%%%not-base64" }
        assertNull(store.get(a))
        assertNull(store.dataStore.data.first()[stringPreferencesKey(DeviceTokenStore.keyFor(a))])
    }
}
