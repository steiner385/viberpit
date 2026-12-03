package com.viberpit.android.bridge

import com.viberpit.android.auth.AesGcmTokenCipher
import com.viberpit.android.auth.DeviceToken
import com.viberpit.android.auth.DeviceTokenStore
import com.viberpit.android.auth.TestTokenStores
import com.viberpit.android.push.PushRecord
import com.viberpit.android.push.PushRecordStore
import com.viberpit.android.push.PushState
import kotlinx.coroutines.runBlocking
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.util.UUID

/** The Kotlin half of the contract check; `web/src/native/contract.test.ts` is the other half. */
class BridgeContractTest {
    @get:Rule val tmp = TemporaryFolder()

    private val server = "https://edge.tail1234.ts.net"

    private val contract: JSONObject by lazy {
        val stream = checkNotNull(javaClass.classLoader?.getResourceAsStream("bridge-contract.json")) {
            "bridge-contract.json missing from the test classpath (copyBridgeContract task)"
        }
        JSONObject(stream.bufferedReader().use { it.readText() })
    }

    private fun store() = TestTokenStores.create(File(tmp.root, "t-${UUID.randomUUID()}.preferences_pb"))

    private fun bridge(store: DeviceTokenStore = store()) = NativeBridge(server, store)

    private fun call(b: NativeBridge, id: Any, method: String, vararg args: Any?): JSONObject {
        val msg = JSONObject().put("id", id).put("method", method).put("args", org.json.JSONArray(args.toList()))
        return JSONObject(checkNotNull(runBlocking { b.handle(msg.toString()) }))
    }

    @Test fun transportAndVersionMatchContract() {
        assertEquals(contract.getString("transport"), BridgeContract.TRANSPORT)
        assertEquals(contract.getInt("version"), BridgeContract.VERSION)
    }

    @Test fun handledMethodsMatchContractNamesAndArity() {
        val methods = contract.getJSONObject("nativeMethods")
        val expected = methods.keys().asSequence().associateWith { methods.getJSONArray(it).length() }
        assertEquals(expected, NativeBridge.METHOD_ARITY)
    }

    @Test fun bridgeVersionAndCapabilities() {
        val b = bridge()
        assertEquals(JSONObject().put("id", 1).put("result", "1").toString(), call(b, 1, "bridgeVersion").toString())
        assertEquals("[]", call(b, "c", "capabilities").getString("result"))
    }

    @Test fun capabilitiesListNotificationsOnlyWhilePushIsActive() {
        val records = PushRecordStore.create(File(tmp.root, "p-${UUID.randomUUID()}.preferences_pb"))
        val b = NativeBridge(server, store(), records)
        assertEquals("[]", call(b, 1, "capabilities").getString("result"))
        runBlocking { records.put(server, PushRecord("https://ntfy.example/up", PushState.Active)) }
        assertEquals("[\"notifications\"]", call(b, 2, "capabilities").getString("result"))
        runBlocking { records.put(server, PushRecord(null, PushState.NeedsSignIn)) }
        assertEquals("[]", call(b, 3, "capabilities").getString("result"))
        // Another server's registration is not this one's.
        runBlocking { records.put("https://other.example", PushRecord("https://ntfy.example/x", PushState.Active)) }
        assertEquals("[]", call(b, 4, "capabilities").getString("result"))
    }

    @Test fun storingATokenTriggersPushRegistration() {
        var stored = 0
        val b = NativeBridge(server, store(), onTokenStored = { stored++ })
        call(b, 1, "storeDeviceToken", "tok-1", "ccas2:abc")
        assertEquals(1, stored)
        call(b, 2, "storeDeviceToken", "", "bad")
        assertEquals(1, stored)
    }

    @Test fun storeThenHasDeviceToken() {
        val store = store()
        val b = bridge(store)
        assertEquals("false", call(b, 1, "hasDeviceToken").getString("result"))
        val stored = call(b, 2, "storeDeviceToken", "tok-1", "ccas2:abc.def")
        assertEquals(2, stored.getInt("id"))
        assertTrue(stored.has("result"))
        assertEquals("true", call(b, 3, "hasDeviceToken").getString("result"))
        assertEquals(DeviceToken("tok-1", "ccas2:abc.def"), runBlocking { store.get(server) })
    }

    @Test fun hasDeviceTokenIsAnErrorWhileTheKeystoreIsUnavailable() {
        // Not "false": the web handshake mints on "false", so a flaky Keystore would pile up rows.
        val key = TestTokenStores.softwareKey()
        val cipher = TestTokenStores.FlakyCipher(AesGcmTokenCipher { key })
        val store = DeviceTokenStore.create(File(tmp.root, "t-${UUID.randomUUID()}.preferences_pb"), cipher)
        val b = bridge(store)
        call(b, 1, "storeDeviceToken", "tok-1", "ccas2:abc")
        cipher.failWith = java.security.KeyStoreException("busy")
        val reply = call(b, 2, "hasDeviceToken")
        assertEquals("native storage unavailable", reply.getString("error"))
        assertFalse(reply.has("result"))
        cipher.failWith = null
        assertEquals("true", call(b, 3, "hasDeviceToken").getString("result"))
    }

    @Test fun badCallsGetAnErrorNotAResult() {
        val store = store()
        val b = bridge(store)
        for ((method, args) in listOf(
            "nope" to arrayOf<Any?>(),
            "hasDeviceToken" to arrayOf<Any?>("extra"),
            "storeDeviceToken" to arrayOf<Any?>("only-one"),
            "storeDeviceToken" to arrayOf<Any?>("", "ccas2:x"),
            "storeDeviceToken" to arrayOf<Any?>("id", "ccas2:x\r\nX-Evil: 1"),
            "storeDeviceToken" to arrayOf<Any?>("id\n2", "ccas2:x"),
            "storeDeviceToken" to arrayOf<Any?>("id", "ccas2:" + "a".repeat(5000)),
            "storeDeviceToken" to arrayOf<Any?>(1, 2),
        )) {
            val reply = call(b, 9, method, *args)
            assertEquals(9, reply.getInt("id"))
            assertTrue("$method ${args.toList()}", reply.has("error"))
            assertFalse(reply.has("result"))
        }
        assertNull(runBlocking { store.get(server) })
    }

    private class FakeVoice(var supported: Boolean = true, var starts: Boolean = true) : VoiceBridge {
        val calls = mutableListOf<String>()

        override suspend fun supported(): Boolean = supported

        override fun start(): Boolean = starts.also { calls += "start" }

        override fun stop() {
            calls += "stop"
        }

        override fun follow(sessionId: String, title: String): Boolean = starts.also { calls += "follow:$sessionId:$title" }

        override fun unfollow() {
            calls += "unfollow"
        }
    }

    @Test fun capabilitiesListVoiceOnlyWhenTheServerServesTheWatch() {
        val voice = FakeVoice(supported = false)
        val b = NativeBridge(server, store(), voice = voice)
        assertEquals("[]", call(b, 1, "capabilities").getString("result"))
        voice.supported = true
        assertEquals("[\"voice\"]", call(b, 2, "capabilities").getString("result"))
    }

    @Test fun voiceMethodsReachTheVoiceSide() {
        val voice = FakeVoice()
        val b = NativeBridge(server, store(), voice = voice)
        assertTrue(call(b, 1, "startVoice").has("result"))
        assertTrue(call(b, 2, "stopVoice").has("result"))
        assertTrue(call(b, 3, "followSession", "s1", "Fix the build").has("result"))
        assertTrue(call(b, 4, "unfollowSession").has("result"))
        assertEquals(listOf("start", "stop", "follow:s1:Fix the build", "unfollow"), voice.calls)
    }

    @Test fun aRefusedStartOrFollowIsAnError() {
        val b = NativeBridge(server, store(), voice = FakeVoice(starts = false))
        assertTrue(call(b, 1, "startVoice").has("error"))
        assertTrue(call(b, 2, "followSession", "s1", "x").has("error"))
    }

    @Test fun followTitlesAreCappedPlainText() {
        val voice = FakeVoice()
        val b = NativeBridge(server, store(), voice = voice)
        call(b, 1, "followSession", "s1", "a".repeat(200))
        call(b, 2, "followSession", "s1", "  <b>Two</b>\nlines\u0000 ")
        assertEquals(listOf("follow:s1:" + "a".repeat(80), "follow:s1:<b>Two</b> lines"), voice.calls)
    }

    @Test fun badFollowArgumentsAreRejected() {
        val voice = FakeVoice()
        val b = NativeBridge(server, store(), voice = voice)
        for (args in listOf(
            arrayOf<Any?>("", "x"),
            arrayOf<Any?>(".", "x"),
            arrayOf<Any?>("..", "x"),
            arrayOf<Any?>(1, "x"),
            arrayOf<Any?>("s1", 2),
            arrayOf<Any?>("s".repeat(200), "x"),
            // It becomes a path segment of the tap's deep link: one segment, nothing else.
            arrayOf<Any?>("a/b", "x"),
            arrayOf<Any?>("s1?x=1", "x"),
            arrayOf<Any?>("s1#x", "x"),
            arrayOf<Any?>("s 1", "x"),
            arrayOf<Any?>("s1\\x", "x"),
        )) {
            val reply = call(b, 9, "followSession", *args)
            assertTrue(args.toList().toString(), reply.has("error"))
        }
        assertTrue(voice.calls.isEmpty())
    }

    @Test fun voiceMethodsWithoutAVoiceSideAreErrors() {
        val b = bridge()
        for (m in listOf("startVoice", "stopVoice", "unfollowSession")) assertTrue(m, call(b, 1, m).has("error"))
        assertTrue(call(b, 2, "followSession", "s1", "x").has("error"))
    }

    @Test fun malformedMessagesGetNoReply() {
        val b = bridge()
        for (raw in listOf(null, "", "not json", "[]", "{}", """{"method":"bridgeVersion","args":[]}""")) {
            assertNull(raw, runBlocking { b.handle(raw) })
        }
    }

    @Test fun acceptsOnlyTheServerOriginsMainFrame() {
        val b = bridge()
        assertTrue(b.accepts(server, isMainFrame = true))
        assertTrue(b.accepts("$server/", isMainFrame = true))
        assertFalse(b.accepts(server, isMainFrame = false))
        assertFalse(b.accepts("https://evil.example", isMainFrame = true))
        assertFalse(b.accepts("https://edge.tail1234.ts.net:8443", isMainFrame = true))
        assertFalse(b.accepts("null", isMainFrame = true))
    }
}
