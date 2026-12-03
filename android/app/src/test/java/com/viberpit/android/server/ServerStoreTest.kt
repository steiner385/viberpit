package com.viberpit.android.server

import android.content.Context
import androidx.test.core.app.ApplicationProvider
import androidx.datastore.preferences.core.edit
import androidx.datastore.preferences.core.stringPreferencesKey
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import java.io.File
import java.util.UUID

@RunWith(RobolectricTestRunner::class)
class ServerStoreTest {
    private fun newStore(onActiveChanged: suspend (String) -> Unit = {}): ServerStore {
        val context = ApplicationProvider.getApplicationContext<Context>()
        val file = File(context.cacheDir, "servers-${UUID.randomUUID()}.preferences_pb")
        val tokens = com.viberpit.android.auth.TestTokenStores.create(
            File(context.cacheDir, "tokens-${UUID.randomUUID()}.preferences_pb"),
        )
        return ServerStore.create(file, tokens, onActiveChanged = onActiveChanged)
    }

    /** The widget refreshes on a server switch: the hook fires once per real change, never for an unsaved origin. */
    @Test fun setActiveReportsOnlyARealChange() = runBlocking {
        val changes = mutableListOf<String>()
        val store = newStore { changes += it }
        store.add("https://a.example", "A")
        store.add("https://b.example", "B")
        store.setActive("https://a.example")
        store.setActive("https://a.example")
        store.setActive("https://unsaved.example")
        store.setActive("https://b.example")
        assertEquals(listOf("https://a.example", "https://b.example"), changes)
    }

    @Test fun startsEmpty() = runBlocking {
        val store = newStore()
        assertEquals(emptyList<SavedServer>(), store.servers.first())
        assertNull(store.active.first())
    }

    @Test fun addSetActiveRemoveRoundTrip() = runBlocking {
        val store = newStore()
        val a = SavedServer("https://a.example", "A")
        val b = SavedServer("https://b.example", "B")
        store.add(a.origin, a.label)
        store.add(b.origin, b.label)
        assertEquals(listOf(a, b), store.servers.first())
        assertNull(store.active.first())

        store.setActive(b.origin)
        assertEquals(b, store.active.first())

        store.remove(a.origin)
        assertEquals(listOf(b), store.servers.first())
        assertEquals(b, store.active.first())
    }

    @Test fun addingSameOriginReplacesLabel() = runBlocking {
        val store = newStore()
        store.add("https://a.example", "Old")
        store.add("https://a.example", "New")
        assertEquals(listOf(SavedServer("https://a.example", "New")), store.servers.first())
    }

    @Test fun removingActiveClearsActive() = runBlocking {
        val store = newStore()
        store.add("https://a.example", "A")
        store.setActive("https://a.example")
        store.remove("https://a.example")
        assertNull(store.active.first())
        assertEquals(emptyList<SavedServer>(), store.servers.first())
    }

    @Test fun setActiveOnUnknownOriginIsIgnored() = runBlocking {
        val store = newStore()
        store.setActive("https://nope.example")
        assertNull(store.active.first())
    }

    @Test fun corruptStoredJsonReadsAsEmpty() = runBlocking {
        val store = newStore()
        store.dataStore.edit { it[stringPreferencesKey("servers")] = "{not json" }
        assertEquals(emptyList<SavedServer>(), store.servers.first())
        assertNull(store.active.first())
    }

    @Test fun clearActiveKeepsSavedServers() = runBlocking {
        val store = newStore()
        store.add("https://a.example", "A")
        store.setActive("https://a.example")
        store.clearActive()
        assertNull(store.active.first())
        assertEquals(listOf(SavedServer("https://a.example", "A")), store.servers.first())
    }

    @Test fun removingAServerClearsItsDeviceTokenOnly() = runBlocking {
        val context = ApplicationProvider.getApplicationContext<Context>()
        val tokens = com.viberpit.android.auth.TestTokenStores.create(
            File(context.cacheDir, "tokens-${UUID.randomUUID()}.preferences_pb"),
        )
        val store = ServerStore.create(File(context.cacheDir, "servers-${UUID.randomUUID()}.preferences_pb"), tokens)
        val token = com.viberpit.android.auth.DeviceToken("id", "ccas2:x")
        store.add("https://a.example", "A")
        store.add("https://b.example", "B")
        tokens.put("https://a.example", token)
        tokens.put("https://b.example", token)
        store.remove("https://a.example")
        assertNull(tokens.get("https://a.example"))
        assertEquals(token, tokens.get("https://b.example"))
    }
}
