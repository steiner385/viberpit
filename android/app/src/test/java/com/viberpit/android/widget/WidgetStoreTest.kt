package com.viberpit.android.widget

import androidx.datastore.preferences.core.edit
import androidx.datastore.preferences.core.stringPreferencesKey
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.util.UUID

class WidgetStoreTest {
    @get:Rule val tmp = TemporaryFolder()

    private val a = "https://a.example.ts.net"
    private val b = "https://b.example.ts.net:8443"
    private val active = MutableStateFlow<String?>(a)
    private val store by lazy { WidgetStore.create(File(tmp.root, "w-${UUID.randomUUID()}.preferences_pb"), active) }

    private fun counts(origin: String, at: Long = 1_000L, stale: Boolean = false) =
        WidgetState.Counts(origin, WidgetState.host(origin), WidgetCounts(1, 2, 3, "s1"), at, stale)

    @Test fun `nothing stored reads as no counts for the active server`() = runBlocking {
        assertEquals(WidgetState.NoCounts(a), store.state.first())
    }

    @Test fun `no active server reads as NoServer whatever is stored`() = runBlocking {
        store.put(counts(a))
        active.value = null
        assertEquals(WidgetState.NoServer, store.state.first())
    }

    @Test fun `every state round-trips`() = runBlocking {
        for (s in listOf(counts(a), counts(a, stale = true), WidgetState.SignIn(a), WidgetState.ServerTooOld(a), WidgetState.NoCounts(a))) {
            assertEquals(s, store.put(s))
            assertEquals(s, store.state.first())
            assertEquals(s, store.current())
        }
        store.put(WidgetState.NoServer)
        assertEquals(WidgetState.NoServer, store.current())
    }

    @Test fun `counts without a session id round-trip`() = runBlocking {
        val s = WidgetState.Counts(a, WidgetState.host(a), WidgetCounts(0, 0, 0, null), 5L, false)
        store.put(s)
        assertEquals(s, store.state.first())
    }

    @Test fun `a failure keeps the same origin's last counts, stale, with their age`() = runBlocking {
        store.put(counts(a, at = 1_234L))
        val settled = store.put(WidgetState.NoCounts(a))
        assertEquals(counts(a, at = 1_234L, stale = true), settled)
        assertEquals(counts(a, at = 1_234L, stale = true), store.state.first())
    }

    @Test fun `a failure never keeps another origin's counts`() = runBlocking {
        store.put(counts(a))
        active.value = b
        assertEquals(WidgetState.NoCounts(b), store.put(WidgetState.NoCounts(b)))
        assertEquals(WidgetState.NoCounts(b), store.state.first())
    }

    @Test fun `another origin's stored counts are never shown after a server switch`() = runBlocking {
        store.put(counts(a))
        active.value = b
        assertEquals(WidgetState.NoCounts(b), store.state.first())
        store.put(WidgetState.SignIn(a))
        assertEquals(WidgetState.NoCounts(b), store.state.first())
    }

    @Test fun `fresh counts replace stale ones`() = runBlocking {
        store.put(counts(a, stale = true))
        store.put(counts(a, at = 9_000L))
        assertEquals(counts(a, at = 9_000L), store.state.first())
    }

    @Test fun `a corrupt stored value reads as no counts and never breaks the flow`() = runBlocking {
        store.dataStore.edit { it[stringPreferencesKey("state")] = "{not json" }
        assertEquals(WidgetState.NoCounts(a), store.state.first())
        store.dataStore.edit { it[stringPreferencesKey("state")] = """{"t":"counts","origin":"$a","needsYou":-1}""" }
        assertEquals(WidgetState.NoCounts(a), store.state.first())
    }

    @Test fun `the host is the origin's host`() {
        assertEquals("a.example.ts.net", WidgetState.host(a))
        assertEquals("b.example.ts.net", WidgetState.host(b))
    }
}
