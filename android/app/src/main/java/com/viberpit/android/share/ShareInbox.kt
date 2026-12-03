package com.viberpit.android.share

/**
 * Share limits; each equals the contract `limits` block in `android/bridge-contract.json`
 * (`BridgeContractTest` fails on drift, and the web's `SHARE_LIMITS` is checked against the same block).
 */
object ShareLimits {
    /** `shareMaxFiles`: the web composer's `MAX_IMAGES`. */
    const val MAX_FILES = 5

    /** `shareMaxFileBytes`: the web composer's `MAX_BYTES` (10 MiB). */
    const val MAX_FILE_BYTES = 10_485_760L

    /** `shareMaxTextChars`. */
    const val MAX_TEXT_CHARS = 100_000

    /** `shareChunkBytes`: 192 KiB raw, 256 KiB of base64 per `readShareChunk` reply. */
    const val CHUNK_BYTES = 196_608
}

/** One shared file as the web sees it; [mime] is sniffed from the bytes, never taken from the sender. */
data class SharedFile(val name: String, val mime: String, val size: Long)

/** The one pending share, bound to the server [origin] that was active when it was shared. */
data class PendingShare(
    val id: String,
    val origin: String,
    val createdAtMs: Long,
    val text: String?,
    val files: List<SharedFile>,
)

/**
 * Where a received share waits until the web pulls it (the web pulls; native never pushes data).
 * Every call is scoped to the asking bridge's server [origin]: a share bound to another origin, or
 * expired, is invisible to it.
 */
interface ShareInbox {
    /** The pending share for [origin], or null when there is none (or it expired). */
    suspend fun pending(origin: String): PendingShare?

    /**
     * At most [ShareLimits.CHUNK_BYTES] of file [fileIndex] from [offset]; an empty array at EOF;
     * null for an unknown, expired or foreign [shareId] or an out-of-range [fileIndex].
     */
    suspend fun readChunk(origin: String, shareId: String, fileIndex: Int, offset: Long): ByteArray?

    /** The web has taken the share: drop it and its files. Unknown ids are a no-op. */
    suspend fun finish(origin: String, shareId: String)
}
