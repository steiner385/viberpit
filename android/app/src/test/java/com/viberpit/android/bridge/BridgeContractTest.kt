package com.viberpit.android.bridge

import com.viberpit.android.auth.AesGcmTokenCipher
import com.viberpit.android.auth.DeviceToken
import com.viberpit.android.auth.DeviceTokenStore
import com.viberpit.android.auth.TestTokenStores
import com.viberpit.android.push.PushRecord
import com.viberpit.android.push.PushRecordStore
import com.viberpit.android.push.PushState
import com.viberpit.android.share.PendingShare
import com.viberpit.android.share.ShareInbox
import com.viberpit.android.share.ShareLimits
import com.viberpit.android.share.SharedFile
import com.viberpit.android.share.Sniff
import com.viberpit.android.voice.VoiceSupport
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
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
import java.util.Base64
import java.util.UUID
import java.util.concurrent.atomic.AtomicInteger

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

    private class FakeVoice(
        var isSupported: Boolean = true,
        var starts: Boolean = true,
        val cache: SupportCache? = null,
    ) : VoiceBridge {
        val calls = mutableListOf<String>()

        override fun supported(): Boolean = cache?.supported() ?: isSupported

        override fun start(): Boolean = starts.also { calls += "start" }

        override fun stop() {
            calls += "stop"
        }

        override suspend fun follow(sessionId: String, title: String): Boolean = starts.also { calls += "follow:$sessionId:$title" }

        override fun unfollow() {
            calls += "unfollow"
        }
    }

    @Test fun capabilitiesListVoiceOnlyWhenTheServerServesTheWatch() {
        val voice = FakeVoice(isSupported = false)
        val b = NativeBridge(server, store(), voice = voice)
        assertEquals("[]", call(b, 1, "capabilities").getString("result"))
        voice.isSupported = true
        assertEquals("[\"voice\"]", call(b, 2, "capabilities").getString("result"))
    }

    /**
     * The voice check is a network read that cannot be interrupted; capabilities() must never
     * wait on it, or the web's 5 s call timeout drops "notifications" too.
     */
    @Test fun aStuckVoiceSupportCheckNeverHoldsUpCapabilities() {
        val records = PushRecordStore.create(File(tmp.root, "p-${UUID.randomUUID()}.preferences_pb"))
        runBlocking { records.put(server, PushRecord("https://ntfy.example/up", PushState.Active)) }
        val gate = CompletableDeferred<VoiceSupport>()
        val asks = AtomicInteger()
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
        try {
            val cache = SupportCache(scope) { asks.incrementAndGet(); gate.await() }
            val b = NativeBridge(server, store(), records, voice = FakeVoice(cache = cache))
            val started = System.nanoTime()
            assertEquals("[\"notifications\"]", call(b, 1, "capabilities").getString("result"))
            assertEquals("[\"notifications\"]", call(b, 2, "capabilities").getString("result"))
            assertTrue(System.nanoTime() - started < 1_000_000_000L)
            assertEquals("one check in flight at a time", 1, asks.get())

            gate.complete(VoiceSupport.Supported)
            val deadline = System.currentTimeMillis() + 5_000
            var caps = ""
            while (System.currentTimeMillis() < deadline) {
                caps = call(b, 3, "capabilities").getString("result")
                if (caps.contains("voice")) break
                Thread.sleep(10)
            }
            assertEquals("[\"notifications\",\"voice\"]", caps)
        } finally {
            scope.cancel()
        }
    }

    @Test fun anUnknownVoiceAnswerIsAskedAgain() {
        val answers = ArrayDeque(listOf(VoiceSupport.Unknown, VoiceSupport.Supported))
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
        try {
            val cache = SupportCache(scope) { synchronized(answers) { answers.removeFirst() } }
            val deadline = System.currentTimeMillis() + 5_000
            while (!cache.supported() && System.currentTimeMillis() < deadline) Thread.sleep(10)
            assertTrue(cache.supported())
        } finally {
            scope.cancel()
        }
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

    @Test fun shareLimitsMatchContract() {
        val limits = contract.getJSONObject("limits")
        val expected = limits.keys().asSequence().filter { it != "shareImageTypes" }.associateWith { limits.getLong(it) }
        assertEquals(
            expected,
            mapOf(
                "shareMaxFiles" to ShareLimits.MAX_FILES.toLong(),
                "shareMaxFileBytes" to ShareLimits.MAX_FILE_BYTES,
                "shareMaxTextChars" to ShareLimits.MAX_TEXT_CHARS.toLong(),
                "shareChunkBytes" to ShareLimits.CHUNK_BYTES.toLong(),
            ),
        )
    }

    @Test fun sniffedImageTypesAreTheContractList() {
        val types = contract.getJSONObject("limits").getJSONArray("shareImageTypes")
        assertEquals((0 until types.length()).map { types.getString(it) }.toSet(), Sniff.ALLOWED)
    }

    @Test fun shareReadyIsAContractWebMethodWithNoArguments() {
        val web = contract.getJSONObject("webMethods")
        assertEquals(0, web.getJSONArray("shareReady").length())
        val msg = JSONObject(NativeBridge.webCall(BridgeContract.WEB_SHARE_READY))
        assertEquals(setOf("method", "args"), msg.keys().asSequence().toSet())
        assertEquals("shareReady", msg.getString("method"))
        assertEquals(0, msg.getJSONArray("args").length())
    }

    @Test fun deviceTokenNeededIsAContractWebMethodWithNoArguments() {
        val web = contract.getJSONObject("webMethods")
        assertEquals(0, web.getJSONArray("deviceTokenNeeded").length())
        val msg = JSONObject(NativeBridge.webCall(BridgeContract.WEB_DEVICE_TOKEN_NEEDED))
        assertEquals("deviceTokenNeeded", msg.getString("method"))
        assertEquals(0, msg.getJSONArray("args").length())
    }

    private class FakeShare(var share: PendingShare? = null, val bytes: ByteArray = ByteArray(0)) : ShareInbox {
        val calls = mutableListOf<String>()

        override suspend fun pending(origin: String): PendingShare? = share?.takeIf { it.origin == origin }

        override suspend fun readChunk(origin: String, shareId: String, fileIndex: Int, offset: Long): ByteArray? {
            calls += "read:$shareId:$fileIndex:$offset"
            val s = share?.takeIf { it.origin == origin && it.id == shareId && fileIndex in it.files.indices } ?: return null
            if (offset >= bytes.size) return ByteArray(0)
            return bytes.copyOfRange(offset.toInt(), minOf(bytes.size, offset.toInt() + ShareLimits.CHUNK_BYTES))
        }

        override suspend fun finish(origin: String, shareId: String) {
            calls += "finish:$shareId"
        }
    }

    private fun aShare(origin: String = server) =
        PendingShare("abc-123", origin, 1L, "hello", listOf(SharedFile("a.png", "image/png", 300_000)))

    @Test fun capabilitiesListShareOnlyWithAnInbox() {
        assertEquals("[]", call(bridge(), 1, "capabilities").getString("result"))
        val b = NativeBridge(server, store(), share = FakeShare())
        assertEquals("[\"share\"]", call(b, 2, "capabilities").getString("result"))
    }

    @Test fun pendingShareIsNullWithAnEmptyInbox() {
        val b = NativeBridge(server, store(), share = FakeShare())
        assertEquals("null", call(b, 1, "pendingShare").getString("result"))
        // A share bound to another origin is not this bridge's.
        val other = NativeBridge(server, store(), share = FakeShare(aShare("https://other.example")))
        assertEquals("null", call(other, 2, "pendingShare").getString("result"))
    }

    @Test fun pendingShareDescribesTheShare() {
        val b = NativeBridge(server, store(), share = FakeShare(aShare()))
        val json = JSONObject(call(b, 1, "pendingShare").getString("result"))
        assertEquals("abc-123", json.getString("id"))
        assertEquals("hello", json.getString("text"))
        val file = json.getJSONArray("files").getJSONObject(0)
        assertEquals("a.png", file.getString("name"))
        assertEquals("image/png", file.getString("mime"))
        assertEquals(300_000L, file.getLong("size"))
        assertFalse("never leaks the origin or timestamp", json.has("origin") || json.has("createdAtMs"))

        val noText = NativeBridge(server, store(), share = FakeShare(aShare().copy(text = null)))
        assertTrue(JSONObject(call(noText, 2, "pendingShare").getString("result")).isNull("text"))
    }

    @Test fun aChunkComesBackAsUnwrappedBase64() {
        val bytes = ByteArray(300_000) { (it % 251).toByte() }
        val b = NativeBridge(server, store(), share = FakeShare(aShare(), bytes))
        val first = call(b, 1, "readShareChunk", "abc-123", "0", "0").getString("result")
        assertFalse(first.contains('\n') || first.contains('\r'))
        val decoded = Base64.getDecoder().decode(first)
        assertEquals(ShareLimits.CHUNK_BYTES, decoded.size)
        assertTrue(bytes.copyOfRange(0, ShareLimits.CHUNK_BYTES).contentEquals(decoded))
        val rest = call(b, 2, "readShareChunk", "abc-123", "0", ShareLimits.CHUNK_BYTES.toString()).getString("result")
        assertEquals(300_000 - ShareLimits.CHUNK_BYTES, Base64.getDecoder().decode(rest).size)
        assertEquals("", call(b, 3, "readShareChunk", "abc-123", "0", "300000").getString("result"))
    }

    @Test fun aChunkOverTheLimitIsRefusedNotForwarded() {
        val oversized = object : ShareInbox {
            override suspend fun pending(origin: String): PendingShare? = aShare()

            override suspend fun readChunk(origin: String, shareId: String, fileIndex: Int, offset: Long): ByteArray =
                ByteArray(ShareLimits.CHUNK_BYTES + 1)

            override suspend fun finish(origin: String, shareId: String) = Unit
        }
        val reply = call(NativeBridge(server, store(), share = oversized), 1, "readShareChunk", "abc-123", "0", "0")
        assertTrue(reply.has("error"))
        assertFalse(reply.has("result"))
    }

    @Test fun anUnknownShareOrFileIsAnError() {
        val b = NativeBridge(server, store(), share = FakeShare(aShare()))
        assertTrue(call(b, 1, "readShareChunk", "other-id", "0", "0").has("error"))
        assertTrue(call(b, 2, "readShareChunk", "abc-123", "1", "0").has("error"))
    }

    @Test fun badShareArgumentsAreRefusedBeforeTheInbox() {
        val inbox = FakeShare(aShare())
        val b = NativeBridge(server, store(), share = inbox)
        for (args in listOf(
            arrayOf<Any?>("abc-123", "-1", "0"),
            arrayOf<Any?>("abc-123", "5", "0"),
            arrayOf<Any?>("abc-123", "1e3", "0"),
            arrayOf<Any?>("abc-123", " 1", "0"),
            arrayOf<Any?>("abc-123", "", "0"),
            arrayOf<Any?>("abc-123", 0, "0"),
            arrayOf<Any?>("abc-123", "0", "-1"),
            arrayOf<Any?>("abc-123", "0", "99999999999"),
            arrayOf<Any?>("abc-123", "0", (ShareLimits.MAX_FILE_BYTES + 1).toString()),
            arrayOf<Any?>("abc-123", "0", "1.5"),
            arrayOf<Any?>("abc-123", "0", "+1"),
            arrayOf<Any?>("abc-123", "0", 0),
            arrayOf<Any?>("a/b", "0", "0"),
            arrayOf<Any?>("", "0", "0"),
            arrayOf<Any?>("a".repeat(65), "0", "0"),
            arrayOf<Any?>("abc_123", "0", "0"),
            arrayOf<Any?>(1, "0", "0"),
        )) {
            val reply = call(b, 9, "readShareChunk", *args)
            assertTrue(args.toList().toString(), reply.has("error"))
            assertFalse(reply.has("result"))
        }
        assertTrue(call(b, 10, "finishShare", "../x").has("error"))
        assertTrue(inbox.calls.isEmpty())
        // The bounds themselves are accepted.
        assertTrue(call(b, 11, "readShareChunk", "abc-123", "0", ShareLimits.MAX_FILE_BYTES.toString()).has("result"))
    }

    @Test fun finishShareReachesTheInbox() {
        val inbox = FakeShare(aShare())
        val b = NativeBridge(server, store(), share = inbox)
        val reply = call(b, 1, "finishShare", "abc-123")
        assertTrue(reply.has("result"))
        assertTrue(reply.isNull("result"))
        assertEquals(listOf("finish:abc-123"), inbox.calls)
    }

    @Test fun shareMethodsWithoutAnInboxAreErrors() {
        val b = bridge()
        assertTrue(call(b, 1, "pendingShare").has("error"))
        assertTrue(call(b, 2, "readShareChunk", "abc-123", "0", "0").has("error"))
        assertTrue(call(b, 3, "finishShare", "abc-123").has("error"))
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
