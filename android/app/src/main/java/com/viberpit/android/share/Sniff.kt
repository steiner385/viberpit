package com.viberpit.android.share

/**
 * The type of a shared file, from its first bytes only: what the sender claims (`Intent.type`,
 * `ContentResolver.getType`, the file name) is never trusted. Only the images the web composer
 * takes are recognised; everything else is null.
 */
object Sniff {
    /** How many leading bytes [mime] needs; more are ignored. */
    const val HEAD_BYTES = 32

    private val EXTENSIONS = linkedMapOf(
        "image/png" to "png",
        "image/jpeg" to "jpg",
        "image/gif" to "gif",
        "image/webp" to "webp",
        "image/heic" to "heic",
        "image/heif" to "heif",
    )

    /** The allowed shared image types: the contract's `limits.shareImageTypes` (BridgeContractTest checks). */
    val ALLOWED: Set<String> = EXTENSIONS.keys

    private val PNG = bytes(0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A)
    private val JPEG = bytes(0xFF, 0xD8, 0xFF)
    private val GIF87 = "GIF87a".toByteArray(Charsets.US_ASCII)
    private val GIF89 = "GIF89a".toByteArray(Charsets.US_ASCII)
    private val RIFF = "RIFF".toByteArray(Charsets.US_ASCII)
    private val WEBP = "WEBP".toByteArray(Charsets.US_ASCII)
    private val FTYP = "ftyp".toByteArray(Charsets.US_ASCII)
    private val HEIC_BRANDS = setOf("heic", "heix", "hevc", "heim", "heis")
    private const val HEIF_BRAND = "mif1"

    /** An allowed image type for a file starting with [head], or null. */
    fun mime(head: ByteArray): String? = when {
        head.startsWith(PNG) -> "image/png"
        head.startsWith(JPEG) -> "image/jpeg"
        head.startsWith(GIF87) || head.startsWith(GIF89) -> "image/gif"
        head.startsWith(RIFF) && head.startsWith(WEBP, at = 8) -> "image/webp"
        // ISO-BMFF: a box size, then `ftyp` and the major brand.
        head.startsWith(FTYP, at = 4) && head.size >= 12 -> when (String(head, 8, 4, Charsets.US_ASCII)) {
            in HEIC_BRANDS -> "image/heic"
            HEIF_BRAND -> "image/heif"
            else -> null
        }
        else -> null
    }

    /** The file extension for an [ALLOWED] type. */
    fun extension(mime: String): String = EXTENSIONS.getValue(mime)

    private fun ByteArray.startsWith(prefix: ByteArray, at: Int = 0): Boolean =
        size >= at + prefix.size && prefix.indices.all { this[at + it] == prefix[it] }

    private fun bytes(vararg values: Int) = ByteArray(values.size) { values[it].toByte() }
}
