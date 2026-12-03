package com.viberpit.android.server

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ServerUrlTest {
    private fun ok(input: String, debug: Boolean = false) =
        ServerUrl.normalize(input, debug).getOrThrow()

    private fun fails(input: String, debug: Boolean = false): String {
        val r = ServerUrl.normalize(input, debug)
        assertTrue("expected failure for '$input' but got $r", r.isFailure)
        val message = r.exceptionOrNull()?.message
        assertTrue("failure needs user-facing copy", !message.isNullOrBlank())
        return message!!
    }

    @Test fun bareHostBecomesHttps() =
        assertEquals("https://viberpit.example.ts.net", ok("viberpit.example.ts.net"))

    @Test fun pathAndTrailingSlashAreDropped() =
        assertEquals("https://host", ok("https://host/x/y/"))

    @Test fun portIsKept() = assertEquals("https://host:8443", ok("host:8443/a"))

    @Test fun hostIsLowercased() = assertEquals("https://host.example", ok("HOST.Example"))

    @Test fun surroundingWhitespaceIsTrimmed() =
        assertEquals("https://host", ok("  https://host  "))

    @Test fun httpAllowedOnTailscaleRange() =
        assertEquals("http://100.101.102.103:8787", ok("http://100.101.102.103:8787"))

    @Test fun bareTailscaleIpGetsHttps() =
        assertEquals("https://100.101.102.103", ok("100.101.102.103"))

    @Test fun httpRangeBoundaries() {
        ok("http://100.64.0.0")
        ok("http://100.127.255.255")
        fails("http://100.63.255.255")
        fails("http://100.128.0.0")
    }

    @Test fun leadingZeroOctetsFail() {
        fails("http://100.064.0.1")
        fails("http://100.64.00.1")
        fails("http://100.64.0.01")
    }

    @Test fun httpToPublicHostFails() {
        fails("http://example.com")
    }

    @Test fun httpToLanIpFails() {
        fails("http://192.168.1.5:8787")
    }

    @Test fun emulatorHostOnlyInDebug() {
        assertEquals("http://10.0.2.2:8787", ok("http://10.0.2.2:8787", debug = true))
        fails("http://10.0.2.2:8787", debug = false)
    }

    @Test fun localhostOnlyInDebug() {
        assertEquals("http://localhost:8787", ok("http://localhost:8787", debug = true))
        fails("http://localhost:8787", debug = false)
    }

    @Test fun httpsAlwaysAllowed() = assertEquals("https://10.0.2.2", ok("https://10.0.2.2"))

    @Test fun otherSchemesFail() {
        fails("ftp://x")
        fails("javascript:alert(1)")
    }

    @Test fun blankFails() {
        fails("")
        fails("   ")
    }

    @Test fun credentialsFail() {
        assertFalse(fails("https://user:pw@host").isBlank())
    }

    @Test fun garbageFails() {
        fails("http://")
        fails("https://exa mple.com")
    }

    /** DNS caps a name at 253 characters; a longer host is refused for typed and linked addresses alike. */
    @Test fun hostLengthIsCappedAtTheDnsLimit() {
        val host253 = List(3) { "a".repeat(63) }.joinToString(".") + "." + "a".repeat(58) + ".ts"
        assertEquals("https://$host253", ok(host253))
        assertEquals("That server address is too long.", fails("a$host253"))
    }
}
