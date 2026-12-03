package com.viberpit.android.server

import android.net.Uri
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner

/** Review Focus 5: every part of a `viberpit://connect` link is untrusted. */
@RunWith(RobolectricTestRunner::class)
class ConnectLinkTest {
    private fun link(server: String) = "viberpit://connect?server=${Uri.encode(server)}"

    private fun ok(raw: String, debug: Boolean = false): String = ConnectLink.parse(Uri.parse(raw), debug).getOrThrow()

    private fun refused(raw: String?, debug: Boolean = false): String {
        val result = ConnectLink.parse(raw?.let(Uri::parse), debug)
        assertTrue("expected '$raw' to be refused, got $result", result.isFailure)
        return result.exceptionOrNull()!!.message!!.also { assertTrue(it.isNotBlank()) }
    }

    @Test fun anHttpsOriginIsAccepted() = assertEquals("https://x.ts.net", ok(link("https://x.ts.net")))

    @Test fun aTailscaleCleartextOriginIsAccepted() =
        assertEquals("http://100.64.0.1:8787", ok(link("http://100.64.0.1:8787")))

    @Test fun cleartextToAnyOtherHostIsRefusedWithTheNormalizersMessage() {
        val expected = ServerUrl.normalize("http://evil.example", debug = false).exceptionOrNull()!!.message
        assertEquals(expected, refused(link("http://evil.example")))
    }

    @Test fun javascriptIsRefused() {
        refused(link("javascript:alert(1)"))
        refused("viberpit://connect?server=javascript:alert(1)")
    }

    @Test fun aPathAndQueryAreReducedToTheOrigin() =
        assertEquals("https://host", ok(link("https://host/path?x")))

    @Test fun credentialsAreRefusedLikeTheNormalizerRefusesThem() {
        assertEquals("Remove the username and password from the address.", refused(link("https://user:pw@host")))
    }

    @Test fun twoServerParametersAreRefused() {
        refused("viberpit://connect?server=${Uri.encode("https://a.example")}&server=${Uri.encode("https://b.example")}")
        refused("viberpit://connect?server=${Uri.encode("https://a.example")}&server=${Uri.encode("https://a.example")}")
        // An encoded name is still the same parameter: Uri decodes names but matches values raw.
        refused("viberpit://connect?server=${Uri.encode("https://a.example")}&serv%65r=${Uri.encode("https://b.example")}")
        refused("viberpit://connect?serv%65r=${Uri.encode("https://b.example")}&server=${Uri.encode("https://a.example")}")
        refused("viberpit://connect?server=${Uri.encode("https://a.example")}&")
    }

    @Test fun anEncodedNameAloneIsStillTheOneServerParameter() =
        assertEquals("https://b.example", ok("viberpit://connect?serv%65r=${Uri.encode("https://b.example")}"))

    @Test fun aValueWithoutAnEqualsSignIsRefused() {
        refused("viberpit://connect?server")
    }

    @Test fun anExtraParameterIsRefused() {
        refused(link("https://x.ts.net") + "&label=Mine")
        refused("viberpit://connect?label=Mine&server=${Uri.encode("https://x.ts.net")}")
    }

    @Test fun noServerParameterIsRefused() {
        refused("viberpit://connect")
        refused("viberpit://connect?")
        refused("viberpit://connect?other=1")
    }

    @Test fun anOverLongValueIsRefused() {
        val prefix = "https://x.ts.net/"
        val atLimit = prefix + "a".repeat(2048 - prefix.length)
        assertEquals(2048, atLimit.length)
        // At the limit it reaches the normalizer; one over never does.
        assertTrue(ConnectLink.parse(Uri.parse(link(atLimit)), false).isSuccess)
        refused(link(atLimit + "x"))
    }

    @Test fun anotherSchemeOrHostIsRefused() {
        refused("https://connect?server=${Uri.encode("https://x.ts.net")}")
        refused("VIBERPIT://connect?server=${Uri.encode("https://x.ts.net")}")
        refused("viberpit://other?server=${Uri.encode("https://x.ts.net")}")
        refused("viberpit://user@connect?server=${Uri.encode("https://x.ts.net")}")
        refused("viberpit://connect:80?server=${Uri.encode("https://x.ts.net")}")
        refused("viberpit://connect/path?server=${Uri.encode("https://x.ts.net")}")
        refused("viberpit://connect?server=${Uri.encode("https://x.ts.net")}#frag")
        refused("viberpit:connect")
        refused(null)
    }

    @Test fun aHostLongerThanDnsAllowsIsRefused() {
        val host253 = List(3) { "a".repeat(63) }.joinToString(".") + "." + "a".repeat(58) + ".ts"
        assertEquals(253, host253.length)
        assertEquals("https://$host253", ok(link("https://$host253")))
        assertEquals("That server address is too long.", refused(link("https://a$host253")))
    }

    @Test fun theEmulatorHostIsDebugOnly() {
        assertEquals("http://10.0.2.2:8787", ok(link("http://10.0.2.2:8787"), debug = true))
        refused(link("http://10.0.2.2:8787"), debug = false)
    }
}
