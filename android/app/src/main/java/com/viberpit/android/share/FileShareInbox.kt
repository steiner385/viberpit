package com.viberpit.android.share

import android.content.Context
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.io.InputStream
import java.io.RandomAccessFile
import java.util.UUID
import kotlin.coroutines.coroutineContext

/** What [FileShareInbox.put] kept. */
sealed interface PutResult {
    /** [skipped] files were refused (not an allowed image, too large, or unreadable). */
    data class Stored(val share: PendingShare, val skipped: Int) : PutResult

    /** No text and no usable file: nothing was stored (an earlier share is kept). */
    data object NothingUsable : PutResult
}

/**
 * The one pending share, on disk: `dir/<id>/<n>` per file and `dir/<id>/manifest.json`, written
 * last, and the whole directory is moved in by one rename, so a share without a readable manifest
 * never existed. Every call runs on [Dispatchers.IO] (the bridge calls in from the main thread)
 * and reads or commits under one lock; [put]'s copying happens outside it.
 */
class FileShareInbox(
    private val dir: File,
    private val clock: () -> Long = System::currentTimeMillis,
) : ShareInbox {
    private val lock = Mutex()

    /** Where [put] copies before committing; a sibling of [dir], so the commit is one rename. */
    private val staging = File(dir.parentFile, "${dir.name}.staging")

    /**
     * Copies [sources] (display name, opener) and [text] into a new share for [origin], replacing
     * any earlier one. Each file is read up to [ShareLimits.MAX_FILE_BYTES] + 1 bytes (one that gets
     * there is refused), typed by [Sniff] and skipped when it is not an allowed image.
     */
    suspend fun put(origin: String, text: String?, sources: List<Pair<String, () -> InputStream>>): PutResult =
        withContext(Dispatchers.IO) {
            val job = coroutineContext[Job]
            val keptText = text?.takeIf { it.length <= ShareLimits.MAX_TEXT_CHARS }
            val id = UUID.randomUUID().toString()
            sweepStaging()
            // Copied outside the lock: a sender whose stream never ends must not stall the bridge.
            val stageDir = File(staging, id)
            if (!stageDir.mkdirs()) throw IOException("share directory not created")
            try {
                val files = mutableListOf<SharedFile>()
                var skipped = 0
                for ((index, source) in sources.withIndex()) {
                    coroutineContext.ensureActive()
                    if (index >= ShareLimits.MAX_FILES) {
                        skipped++
                        continue
                    }
                    val n = files.size
                    val target = File(stageDir, n.toString())
                    val copied = try {
                        copy(source.second, target) { job?.isActive != false }
                    } catch (e: CancellationException) {
                        throw e // an IllegalStateException too: never mistaken for a faulty sender
                    } catch (_: IOException) {
                        null
                    } catch (_: RuntimeException) {
                        // A missing grant (SecurityException) or whatever the provider threw across
                        // the binder (IllegalState, UnsupportedOperation, NullPointer...): skip the file.
                        null
                    }
                    coroutineContext.ensureActive()
                    if (copied == null) {
                        target.delete()
                        skipped++
                    } else {
                        files += SharedFile(displayName(source.first, n, copied.first), copied.first, copied.second)
                    }
                }
                if (keptText == null && files.isEmpty()) {
                    stageDir.deleteRecursively()
                    return@withContext PutResult.NothingUsable
                }
                val share = PendingShare(id, origin, clock(), keptText, files)
                writeManifest(stageDir, share)
                lock.withLock {
                    // One rename commits it: the share appears whole or not at all.
                    if (!dir.isDirectory && !dir.mkdirs()) throw IOException("inbox directory not created")
                    if (!stageDir.renameTo(File(dir, id))) throw IOException("share not committed")
                    // Only now: a failed copy never costs the user the share already waiting.
                    dir.listFiles()?.filter { it.name != id }?.forEach { it.deleteRecursively() }
                }
                PutResult.Stored(share, skipped)
            } catch (e: Throwable) {
                stageDir.deleteRecursively()
                throw e
            }
        }

    /** Copies a dead process left in [staging] (a live copy is younger than [TTL_MS]). */
    private fun sweepStaging() {
        val now = clock()
        staging.listFiles()?.filter { now - it.lastModified() > TTL_MS }?.forEach { it.deleteRecursively() }
    }

    override suspend fun pending(origin: String): PendingShare? = locked { current()?.takeIf { it.origin == origin } }

    override suspend fun readChunk(origin: String, shareId: String, fileIndex: Int, offset: Long): ByteArray? = locked {
        val share = current()?.takeIf { it.origin == origin && it.id == shareId } ?: return@locked null
        val file = share.files.getOrNull(fileIndex) ?: return@locked null
        if (offset < 0 || offset > file.size) return@locked null
        val length = minOf(ShareLimits.CHUNK_BYTES.toLong(), file.size - offset).toInt()
        RandomAccessFile(File(File(dir, share.id), fileIndex.toString()), "r").use { raf ->
            raf.seek(offset)
            ByteArray(length).also { raf.readFully(it) }
        }
    }

    override suspend fun finish(origin: String, shareId: String) = locked<Unit> {
        val share = current()?.takeIf { it.origin == origin && it.id == shareId } ?: return@locked
        File(dir, share.id).deleteRecursively()
    }

    private suspend fun <T> locked(block: () -> T): T = withContext(Dispatchers.IO) { lock.withLock { block() } }

    /**
     * The live share, or null. Anything else in [dir] (an expired share, an unreadable or
     * inconsistent manifest, a copy a dead process left behind) is deleted on the way.
     */
    private fun current(): PendingShare? {
        val entries = dir.listFiles() ?: return null
        val now = clock()
        val live = entries.mapNotNull { entry ->
            val share = if (entry.isDirectory) readManifest(entry) else null
            val age = share?.let { now - it.createdAtMs }
            // A clock that went back is treated as expired too: the TTL must not stretch.
            if (share == null || age == null || age < 0 || age > TTL_MS) {
                entry.deleteRecursively()
                null
            } else {
                share
            }
        }.sortedByDescending { it.createdAtMs }
        live.drop(1).forEach { File(dir, it.id).deleteRecursively() }
        return live.firstOrNull()
    }

    private fun readManifest(shareDir: File): PendingShare? {
        val file = File(shareDir, MANIFEST)
        if (!file.isFile || file.length() > MAX_MANIFEST_BYTES) return null
        return try {
            val json = JSONObject(file.readText())
            val id = json.getString("id").takeIf { it == shareDir.name && SHARE_ID.matches(it) } ?: return null
            val text = if (json.isNull("text")) null else json.getString("text").takeIf { it.length <= ShareLimits.MAX_TEXT_CHARS } ?: return null
            val array = json.getJSONArray("files")
            if (array.length() > ShareLimits.MAX_FILES) return null
            val files = (0 until array.length()).map { i ->
                val f = array.getJSONObject(i)
                val stored = File(shareDir, i.toString())
                val size = f.getLong("size")
                val mime = f.getString("mime")
                val name = f.getString("name")
                if (mime !in Sniff.ALLOWED || size !in 1..ShareLimits.MAX_FILE_BYTES || !stored.isFile || stored.length() != size ||
                    !SAFE_NAME.matches(name)
                ) {
                    return null
                }
                SharedFile(name, mime, size)
            }
            PendingShare(id, json.getString("origin"), json.getLong("createdAtMs"), text, files)
        } catch (_: JSONException) {
            null
        } catch (_: IOException) {
            null
        }
    }

    private fun writeManifest(shareDir: File, share: PendingShare) {
        val json = JSONObject()
            .put("id", share.id)
            .put("origin", share.origin)
            .put("createdAtMs", share.createdAtMs)
            .put("text", share.text ?: JSONObject.NULL)
            .put("files", JSONArray(share.files.map { JSONObject().put("name", it.name).put("mime", it.mime).put("size", it.size) }))
        val temp = File(shareDir, "$MANIFEST.tmp")
        FileOutputStream(temp).use { out ->
            out.write(json.toString().toByteArray())
            out.fd.sync()
        }
        if (!temp.renameTo(File(shareDir, MANIFEST))) throw IOException("manifest not committed")
    }

    companion object {
        /** A pending share expires this long after it was shared. */
        const val TTL_MS = 10 * 60_000L

        private const val MANIFEST = "manifest.json"
        private const val READ_BUFFER = 64 * 1024
        private const val MAX_NAME = 80

        /** Text at its limit is at most 6 bytes per char once JSON-escaped, plus the file list. */
        private const val MAX_MANIFEST_BYTES = ShareLimits.MAX_TEXT_CHARS * 6L + 16_384
        private val SHARE_ID = Regex("[A-Za-z0-9-]{1,64}")
        private val SAFE_NAME = Regex("[A-Za-z0-9._ -]{1,$MAX_NAME}")
        private val UNSAFE_CHARS = Regex("[^A-Za-z0-9._ -]")

        @Volatile private var instance: FileShareInbox? = null

        /** Process-wide inbox: the share target and every bridge must share one lock. */
        fun get(context: Context): FileShareInbox = instance ?: synchronized(this) {
            instance ?: FileShareInbox(File(context.applicationContext.noBackupFilesDir, "share-inbox"))
                .also { instance = it }
        }

        /**
         * Copies at most limit + 1 bytes of [open]'s stream into [target]: (sniffed type, size), or
         * null when the file is not an allowed image or reaches the limit. Stops early on a bad head.
         */
        private fun copy(open: () -> InputStream, target: File, alive: () -> Boolean): Pair<String, Long>? = open().use { input ->
            val head = ByteArray(Sniff.HEAD_BYTES)
            var headLength = 0
            while (headLength < head.size) {
                if (!alive()) return null
                val r = input.read(head, headLength, head.size - headLength)
                if (r < 0) break
                headLength += r
            }
            val mime = Sniff.mime(head.copyOf(headLength)) ?: return null
            val limit = ShareLimits.MAX_FILE_BYTES + 1
            var total = headLength.toLong()
            FileOutputStream(target).use { out ->
                out.write(head, 0, headLength)
                val buffer = ByteArray(READ_BUFFER)
                while (total < limit) {
                    if (!alive()) return null
                    val r = input.read(buffer, 0, minOf(buffer.size.toLong(), limit - total).toInt())
                    if (r < 0) break
                    out.write(buffer, 0, r)
                    total += r
                }
            }
            if (total > ShareLimits.MAX_FILE_BYTES) null else mime to total
        }

        /** [raw] reduced to `[A-Za-z0-9._ -]`, at most [MAX_NAME] chars, with [mime]'s extension forced. */
        internal fun displayName(raw: String, n: Int, mime: String): String {
            val ext = Sniff.extension(mime)
            val cleaned = raw.take(1024).replace(UNSAFE_CHARS, "").trim(' ', '.')
            val base = (if ('.' in cleaned) cleaned.substringBeforeLast('.') else cleaned).trim(' ', '.')
                .ifEmpty { "shared-${n + 1}" }
            return base.take(MAX_NAME - ext.length - 1).trimEnd(' ', '.') + "." + ext
        }
    }
}
