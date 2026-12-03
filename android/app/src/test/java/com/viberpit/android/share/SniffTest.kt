package com.viberpit.android.share

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class SniffTest {
    private fun bytes(vararg values: Int) = ByteArray(values.size) { values[it].toByte() }

    private fun ascii(s: String) = s.toByteArray(Charsets.US_ASCII)

    /** An ISO-BMFF `ftyp` box with major [brand]. */
    private fun ftyp(brand: String) = bytes(0, 0, 0, 0x18) + ascii("ftyp") + ascii(brand) + ByteArray(12)

    @Test fun allowedSignatures() {
        assertEquals("image/png", Sniff.mime(bytes(0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0, 0, 0, 0x0D)))
        assertEquals("image/jpeg", Sniff.mime(bytes(0xFF, 0xD8, 0xFF, 0xE0, 0, 0x10)))
        assertEquals("image/gif", Sniff.mime(ascii("GIF87a") + ByteArray(6)))
        assertEquals("image/gif", Sniff.mime(ascii("GIF89a") + ByteArray(6)))
        assertEquals("image/webp", Sniff.mime(ascii("RIFF") + bytes(0x24, 0, 0, 0) + ascii("WEBPVP8 ")))
        for (brand in listOf("heic", "heix", "hevc", "heim", "heis")) assertEquals(brand, "image/heic", Sniff.mime(ftyp(brand)))
        assertEquals("image/heif", Sniff.mime(ftyp("mif1")))
    }

    @Test fun everythingElseIsNull() {
        assertNull("apk", Sniff.mime(bytes(0x50, 0x4B, 0x03, 0x04, 0x14, 0, 0, 0)))
        assertNull("html", Sniff.mime(ascii("<!DOCTYPE html><html><body>")))
        assertNull("empty", Sniff.mime(ByteArray(0)))
        assertNull("mp4", Sniff.mime(ftyp("isom")))
        assertNull("riff wave", Sniff.mime(ascii("RIFF") + bytes(0x24, 0, 0, 0) + ascii("WAVEfmt ")))
        assertNull("truncated png", Sniff.mime(bytes(0x89, 0x50, 0x4E, 0x47)))
        assertNull("truncated jpeg", Sniff.mime(bytes(0xFF, 0xD8)))
        assertNull("gif lookalike", Sniff.mime(ascii("GIF88a")))
        assertNull("ftyp too short", Sniff.mime(bytes(0, 0, 0, 0x18) + ascii("ftyphe")))
    }

    @Test fun eachAllowedTypeHasAnExtension() {
        assertEquals(
            mapOf(
                "image/png" to "png",
                "image/jpeg" to "jpg",
                "image/gif" to "gif",
                "image/webp" to "webp",
                "image/heic" to "heic",
                "image/heif" to "heif",
            ),
            Sniff.ALLOWED.associateWith { Sniff.extension(it) },
        )
    }
}
