package com.viberpit.android.share

import com.viberpit.android.auth.TestTokenStores
import com.viberpit.android.bridge.NativeBridge
import kotlinx.coroutines.asCoroutineDispatcher
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withContext
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.ByteArrayInputStream
import java.io.File
import java.io.IOException
import java.io.InputStream
import java.util.concurrent.Executors

class FileShareInboxTest {
    @get:Rule val tmp = TemporaryFolder()

    private val origin = "https://edge.tail1234.ts.net"
    private var now = 1_000_000L
    private val dir by lazy { tmp.newFolder("inbox") }
    private val inbox by lazy { FileShareInbox(dir) { now } }

    private val pngHead = byteArrayOf(0x89.toByte(), 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A)

    private fun png(size: Int): ByteArray = ByteArray(size) { if (it < pngHead.size) pngHead[it] else (it % 251).toByte() }

    private fun source(name: String, bytes: ByteArray): Pair<String, () -> InputStream> = name to { ByteArrayInputStream(bytes) }

    /** An endless PNG-headed stream that counts what was read from it. */
    private class CountingStream(private val limit: Long = Long.MAX_VALUE) : InputStream() {
        var read = 0L
        var closed = false
        private val head = byteArrayOf(0x89.toByte(), 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A)

        override fun read(): Int {
            if (read >= limit) return -1
            val b = if (read < head.size) head[read.toInt()].toInt() and 0xFF else 7
            read++
            return b
        }

        override fun read(b: ByteArray, off: Int, len: Int): Int {
            if (len == 0) return 0
            if (read >= limit) return -1
            val n = minOf(len.toLong(), limit - read).toInt()
            for (i in 0 until n) b[off + i] = read().toByte()
            return n
        }

        override fun close() {
            closed = true
        }
    }

    private fun put(text: String?, vararg sources: Pair<String, () -> InputStream>) = runBlocking { inbox.put(origin, text, sources.toList()) }

    private fun stored(result: PutResult): PutResult.Stored = result as? PutResult.Stored ?: throw AssertionError("not stored: $result")

    private fun readAll(share: PendingShare, index: Int): ByteArray = runBlocking {
        val out = java.io.ByteArrayOutputStream()
        var offset = 0L
        while (true) {
            val chunk = checkNotNull(inbox.readChunk(origin, share.id, index, offset))
            assertTrue(chunk.size <= ShareLimits.CHUNK_BYTES)
            if (chunk.isEmpty()) break
            out.write(chunk)
            offset += chunk.size
        }
        out.toByteArray()
    }

    @Test fun textOnlyIsStored() {
        val share = stored(put("hello")).share
        assertEquals("hello", share.text)
        assertTrue(share.files.isEmpty())
        assertEquals(origin, share.origin)
        assertEquals(now, share.createdAtMs)
        assertTrue(Regex("[A-Za-z0-9-]{1,64}").matches(share.id))
        assertEquals(share, runBlocking { inbox.pending(origin) })
    }

    @Test fun nothingUsableStoresNothing() {
        assertEquals(PutResult.NothingUsable, put(null, source("a.png", "<html>".toByteArray())))
        assertEquals(PutResult.NothingUsable, put(null))
        assertNull(runBlocking { inbox.pending(origin) })
        assertTrue(dir.listFiles()!!.isEmpty())
    }

    @Test fun aFileOfExactlyTheLimitIsStoredAndOneByteMoreIsSkipped() {
        val exact = CountingStream(ShareLimits.MAX_FILE_BYTES)
        val result = stored(put(null, "exact.png" to { exact }))
        assertEquals(0, result.skipped)
        assertEquals(ShareLimits.MAX_FILE_BYTES, result.share.files.single().size)
        assertTrue(exact.closed)

        val endless = CountingStream()
        val over = put("t", "big.png" to { endless })
        assertEquals(1, stored(over).skipped)
        assertTrue(stored(over).share.files.isEmpty())
        // The read stops at limit + 1, however long the stream is.
        assertEquals(ShareLimits.MAX_FILE_BYTES + 1, endless.read)
        assertTrue(endless.closed)
    }

    @Test fun aSizeLimitedFileLeavesNoPartialCopyBehind() {
        val share = stored(put("t", "big.png" to { CountingStream() })).share
        val shareDir = File(dir, share.id)
        assertEquals(setOf("manifest.json"), shareDir.list()!!.toSet())
    }

    @Test fun htmlNamedPngIsSkipped() {
        val result = stored(put("t", source("photo.png", "<!DOCTYPE html><script>alert(1)</script>".toByteArray()), source("b.png", png(100))))
        assertEquals(1, result.skipped)
        assertEquals(listOf(SharedFile("b.png", "image/png", 100)), result.share.files)
        // Stored files are numbered by stored position, so the reader sees no gap.
        assertTrue(png(100).contentEquals(readAll(result.share, 0)))
    }

    @Test fun anOpenerThatThrowsIsSkipped() {
        val result = stored(put("t", "gone.png" to { throw SecurityException("no grant") }, "io.png" to { throw IOException("x") }))
        assertEquals(2, result.skipped)
    }

    @Test fun aProviderFailingWithAnyRuntimeExceptionSkipsOnlyThatFile() {
        val failsMidRead = object : InputStream() {
            private var served = 0

            override fun read(): Int {
                if (served < pngHead.size) return pngHead[served++].toInt() and 0xFF
                throw IllegalStateException("provider died")
            }
        }
        val result = stored(
            put(
                null,
                "ise.png" to { throw IllegalStateException("x") },
                "uoe.png" to { throw UnsupportedOperationException("x") },
                "npe.png" to { throw NullPointerException("x") },
                "mid.png" to { failsMidRead },
                source("ok.png", png(40)),
            ),
        )
        assertEquals(4, result.skipped)
        assertEquals(listOf("ok.png"), result.share.files.map { it.name })
        assertTrue(png(40).contentEquals(readAll(result.share, 0)))
    }

    @Test fun cancellationIsNotMistakenForAFaultySender() {
        val thrown = runCatching {
            put(null, "c.png" to { throw kotlinx.coroutines.CancellationException("cancelled") })
        }.exceptionOrNull()
        assertTrue("$thrown", thrown is kotlinx.coroutines.CancellationException)
        assertTrue(dir.listFiles()!!.isEmpty())
    }

    @Test fun orphanedStagingCopiesAreSweptByTheInboxClock() {
        val staging = File(tmp.root, "inbox.staging")
        val modified = 1_700_000_000_000L
        val orphan = File(staging, "dead").apply { mkdirs() }
        File(orphan, "0").writeBytes(png(20))
        val fresh = File(staging, "live").apply { mkdirs() }
        assertTrue(orphan.setLastModified(modified))
        now = modified + FileShareInbox.TTL_MS + 1_000
        assertTrue(fresh.setLastModified(now - 1_000))
        stored(put("t"))
        assertFalse("a dead process's copy is swept", orphan.exists())
        assertTrue("a copy still in progress is kept", fresh.exists())
    }

    @Test fun moreThanTheFileLimitIsSkipped() {
        val sources = (0..6).map { source("p$it.png", png(50)) }.toTypedArray()
        val result = stored(put(null, *sources))
        assertEquals(ShareLimits.MAX_FILES, result.share.files.size)
        assertEquals(2, result.skipped)
    }

    @Test fun displayNamesAreMadeSafe() {
        val jpeg = byteArrayOf(0xFF.toByte(), 0xD8.toByte(), 0xFF.toByte(), 0xE0.toByte(), 1, 2, 3)
        val result = stored(
            put(
                null,
                source("../../x", png(20)),
                source("holiday.jpeg.exe", jpeg),
                source("", png(20)),
                source("‮gnp.exe", png(20)),
                source("a".repeat(300) + ".png", png(20)),
            ),
        )
        val names = result.share.files.map { it.name }
        assertEquals("x.png", names[0])
        assertEquals("holiday.jpeg.jpg", names[1])
        assertEquals("shared-3.png", names[2])
        assertEquals("gnp.png", names[3])
        assertEquals(80, names[4].length)
        assertTrue(names[4].endsWith(".png"))
        for (name in names) assertTrue(name, Regex("[A-Za-z0-9._ -]{1,80}").matches(name))
        assertEquals("image/jpeg", result.share.files[1].mime)
    }

    @Test fun chunksReassembleByteIdentical() {
        val bytes = png(1_048_576)
        val share = stored(put(null, source("big.png", bytes))).share
        assertTrue(bytes.contentEquals(readAll(share, 0)))
        // Past the end is an error, the end itself is empty.
        assertEquals(0, runBlocking { inbox.readChunk(origin, share.id, 0, bytes.size.toLong()) }!!.size)
        assertNull(runBlocking { inbox.readChunk(origin, share.id, 0, bytes.size + 1L) })
        assertNull(runBlocking { inbox.readChunk(origin, share.id, 1, 0) })
        assertNull(runBlocking { inbox.readChunk(origin, "other", 0, 0) })
        assertNull(runBlocking { inbox.readChunk("https://other.example", share.id, 0, 0) })
    }

    @Test fun theShareExpiresAfterTenMinutes() {
        val share = stored(put("t", source("a.png", png(20)))).share
        now += 10 * 60_000L
        assertNotNull(runBlocking { inbox.pending(origin) })
        now += 1
        assertNull(runBlocking { inbox.pending(origin) })
        assertFalse(File(dir, share.id).exists())
        assertTrue(dir.listFiles()!!.isEmpty())
    }

    @Test fun anExpiredShareCannotBeRead() {
        val share = stored(put("t", source("a.png", png(20)))).share
        now += 10 * 60_000L + 1
        assertNull(runBlocking { inbox.readChunk(origin, share.id, 0, 0) })
        assertFalse(File(dir, share.id).exists())
    }

    @Test fun aClockThatWentBackExpiresTheShare() {
        stored(put("t"))
        now -= 1
        assertNull(runBlocking { inbox.pending(origin) })
    }

    @Test fun aDifferentOriginGetsNothing() {
        val share = stored(put("t", source("a.png", png(20)))).share
        assertNull(runBlocking { inbox.pending("https://other.example") })
        runBlocking { inbox.finish("https://other.example", share.id) }
        // Still there for its own origin: another server's page can neither see nor drop it.
        assertEquals(share, runBlocking { inbox.pending(origin) })
    }

    @Test fun switchingTheActiveServerNeverHandsTheShareToTheOtherServersBridge() {
        stored(put("for edge"))
        val tokens = TestTokenStores.create(File(tmp.root, "t.preferences_pb"))
        val other = NativeBridge("https://other.example", tokens, share = inbox)
        val reply = runBlocking { other.handle("""{"id":1,"method":"pendingShare","args":[]}""") }
        assertEquals("null", JSONObject(reply!!).getString("result"))
        val own = NativeBridge(origin, tokens, share = inbox)
        val mine = JSONObject(runBlocking { own.handle("""{"id":2,"method":"pendingShare","args":[]}""") }!!)
        assertEquals("for edge", JSONObject(mine.getString("result")).getString("text"))
    }

    @Test fun aSecondPutReplacesTheFirst() {
        val first = stored(put("one", source("a.png", png(20)))).share
        val second = stored(put("two", source("b.png", png(30)))).share
        assertNotEquals(first.id, second.id)
        assertFalse(File(dir, first.id).exists())
        assertEquals(setOf(second.id), dir.list()!!.toSet())
        assertEquals(second, runBlocking { inbox.pending(origin) })
        assertNull(runBlocking { inbox.readChunk(origin, first.id, 0, 0) })
    }

    @Test fun finishTwiceIsANoOp() {
        val share = stored(put("t", source("a.png", png(20)))).share
        runBlocking { inbox.finish(origin, share.id) }
        assertNull(runBlocking { inbox.pending(origin) })
        assertFalse(File(dir, share.id).exists())
        runBlocking { inbox.finish(origin, share.id) }
        runBlocking { inbox.finish(origin, "never-existed") }
    }

    @Test fun aCorruptManifestIsDropped() {
        val share = stored(put("t", source("a.png", png(20)))).share
        File(File(dir, share.id), "manifest.json").writeText("{not json")
        assertNull(runBlocking { inbox.pending(origin) })
        assertFalse(File(dir, share.id).exists())
    }

    @Test fun aManifestThatDisagreesWithItsFilesIsDropped() {
        val tampered = listOf<(File, JSONObject) -> Unit>(
            { d, _ -> File(d, "0").appendBytes(ByteArray(1)) },
            { d, _ -> File(d, "0").delete() },
            { _, m -> m.getJSONArray("files").getJSONObject(0).put("mime", "text/html") },
            { _, m -> m.put("id", "../escape") },
            { _, m -> m.remove("origin") },
            { _, m -> m.put("text", "x".repeat(ShareLimits.MAX_TEXT_CHARS + 1)) },
        )
        for ((i, tamper) in tampered.withIndex()) {
            val share = stored(put("t", source("a.png", png(20)))).share
            val shareDir = File(dir, share.id)
            val manifest = File(shareDir, "manifest.json")
            val json = JSONObject(manifest.readText())
            tamper(shareDir, json)
            manifest.writeText(json.toString())
            assertNull("case $i", runBlocking { inbox.pending(origin) })
            assertFalse("case $i", shareDir.exists())
        }
    }

    @Test fun aLeftoverPartialShareIsCleanedUp() {
        // A process that died mid-copy leaves a directory with no manifest.
        val partial = File(dir, "dead-share").apply { mkdirs() }
        File(partial, "0").writeBytes(png(20))
        assertNull(runBlocking { inbox.pending(origin) })
        assertFalse(partial.exists())
    }

    @Test fun theManifestIsWrittenLastAndAtomically() {
        val share = stored(put("t", source("a.png", png(20)))).share
        assertEquals(setOf("0", "manifest.json"), File(dir, share.id).list()!!.toSet())
    }

    @Test fun aSenderThatNeverFinishesDoesNotStallTheBridge() {
        val first = stored(put("waiting")).share
        val release = java.util.concurrent.CountDownLatch(1)
        val stuck = object : InputStream() {
            override fun read(): Int {
                release.await()
                return -1
            }
        }
        val pool = Executors.newSingleThreadExecutor()
        try {
            val slow = pool.submit<PutResult> { runBlocking { inbox.put(origin, "slow", listOf("a.png" to { stuck })) } }
            Thread.sleep(100) // the copy is now blocked in read()
            // Reads and finish still answer, and the share already waiting is still there.
            val seen = runBlocking { kotlinx.coroutines.withTimeout(2_000) { inbox.pending(origin) } }
            assertEquals(first, seen)
            release.countDown()
            assertEquals("slow", stored(slow.get(5, java.util.concurrent.TimeUnit.SECONDS)).share.text)
            assertEquals("slow", runBlocking { inbox.pending(origin) }?.text)
            assertFalse("staging is emptied by the commit", File(tmp.root, "inbox.staging").listFiles()!!.isNotEmpty())
        } finally {
            release.countDown()
            pool.shutdownNow()
        }
    }

    @Test fun diskWorkNeverRunsOnTheCallersThread() {
        val caller = Executors.newSingleThreadExecutor { Thread(it, "caller-main") }.asCoroutineDispatcher()
        try {
            var openedOn: String? = null
            runBlocking {
                withContext(caller) {
                    inbox.put(origin, null, listOf("a.png" to { openedOn = Thread.currentThread().name; ByteArrayInputStream(png(20)) }))
                }
            }
            assertNotNull(openedOn)
            assertNotEquals("caller-main", openedOn)
        } finally {
            caller.close()
        }
    }
}
