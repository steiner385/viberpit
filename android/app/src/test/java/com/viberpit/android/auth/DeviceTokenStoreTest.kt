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

    @Test fun clearIfCurrentClearsOnlyThatToken() = runBlocking {
        val store = TestTokenStores.create(newFile())
        store.put(a, DeviceToken("id-new", "ccas2:new"))
        store.clearIfCurrent(a, DeviceToken("id-old", "ccas2:old"))
        assertEquals(DeviceToken("id-new", "ccas2:new"), store.get(a))
        store.clearIfCurrent(a, DeviceToken("id-new", "ccas2:new"))
        assertNull(store.get(a))
        store.clearIfCurrent(a, DeviceToken("id-new", "ccas2:new")) // nothing stored: no-op
        assertNull(store.get(a))
    }

    @Test fun clearIfCurrentKeepsATransientlyUnreadableToken() = runBlocking {
        val key = TestTokenStores.softwareKey()
        val cipher = TestTokenStores.FlakyCipher(AesGcmTokenCipher { key })
        val store = DeviceTokenStore.create(newFile(), cipher)
        store.put(a, DeviceToken("id-a", "ccas2:aaa"))
        cipher.failWith = java.security.KeyStoreException("busy")
        store.clearIfCurrent(a, DeviceToken("id-a", "ccas2:aaa"))
        cipher.failWith = null
        assertEquals(DeviceToken("id-a", "ccas2:aaa"), store.get(a))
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

    @Test fun transientKeystoreFailureIsUnavailableAndKeepsTheToken() = runBlocking {
        val key = TestTokenStores.softwareKey()
        val cipher = TestTokenStores.FlakyCipher(AesGcmTokenCipher { key })
        val store = DeviceTokenStore.create(newFile(), cipher)
        store.put(a, DeviceToken("id-a", "ccas2:aaa"))
        for (transient in listOf(java.security.KeyStoreException("busy"), java.security.ProviderException("vendor"))) {
            cipher.failWith = transient
            assertEquals(TokenLookup.Unavailable, store.lookup(a))
            assertNull(store.get(a))
            cipher.failWith = null
            assertEquals(TokenLookup.Present(DeviceToken("id-a", "ccas2:aaa")), store.lookup(a))
        }
    }

    @Test fun lookupDistinguishesAbsentFromDead() = runBlocking {
        val store = TestTokenStores.create(newFile())
        assertEquals(TokenLookup.Absent, store.lookup(a))
        store.dataStore.edit { it[stringPreferencesKey(DeviceTokenStore.keyFor(a))] = "%%%not-base64" }
        assertEquals(TokenLookup.Absent, store.lookup(a))
    }

    @Test fun corruptEntryIsDropped() = runBlocking {
        val store = TestTokenStores.create(newFile())
        store.dataStore.edit { it[stringPreferencesKey(DeviceTokenStore.keyFor(a))] = "%%%not-base64" }
        assertNull(store.get(a))
        assertNull(store.dataStore.data.first()[stringPreferencesKey(DeviceTokenStore.keyFor(a))])
    }
}
