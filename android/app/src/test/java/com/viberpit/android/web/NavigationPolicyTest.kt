package com.viberpit.android.web

import com.viberpit.android.web.NavigationPolicy.Decision
import org.junit.Assert.assertEquals
import org.junit.Test

class NavigationPolicyTest {
    private val https = "https://edge.tail1234.ts.net"

    private fun decide(url: String, origin: String = https) = NavigationPolicy.decide(origin, url)

    @Test fun sameOriginStaysInWebView() {
        assertEquals(Decision.InWebView, decide("https://edge.tail1234.ts.net/sessions/1?x=2#f"))
        assertEquals(Decision.InWebView, decide("https://EDGE.tail1234.ts.net"))
    }

    @Test fun defaultPortIsSameOrigin() {
        assertEquals(Decision.InWebView, decide("https://edge.tail1234.ts.net:443/a"))
    }

    @Test fun externalHttpsOpensCustomTab() {
        assertEquals(Decision.CustomTab, decide("https://github.com/steiner385/viberpit/pull/1"))
    }

    @Test fun sameHostDifferentPortIsExternal() {
        assertEquals(Decision.CustomTab, decide("https://edge.tail1234.ts.net:8443/"))
        assertEquals(
            Decision.CustomTab,
            decide("http://100.64.0.5:8000/", origin = "http://100.64.0.5:8787"),
        )
    }

    @Test fun schemeMismatchIsExternal() {
        assertEquals(Decision.CustomTab, decide("http://edge.tail1234.ts.net/"))
    }

    @Test fun lookalikeHostsAreExternal() {
        assertEquals(Decision.CustomTab, decide("https://edge.tail1234.ts.net.evil.com/"))
        assertEquals(Decision.CustomTab, decide("https://edge.tail1234.ts.net@evil.com/"))
    }

    @Test fun nonWebSchemesAreDenied() {
        assertEquals(Decision.Deny, decide("javascript:alert(1)"))
        assertEquals(Decision.Deny, decide("file:///etc/passwd"))
        assertEquals(Decision.Deny, decide("intent://scan/#Intent;scheme=zxing;end"))
        assertEquals(Decision.Deny, decide("content://x/y"))
        assertEquals(Decision.Deny, decide("not a url"))
        assertEquals(Decision.Deny, decide(""))
    }

    @Test fun recoveryPrefersSameOriginLastGoodElseRoot() {
        assertEquals("https://edge.tail1234.ts.net/a", NavigationPolicy.recoveryUrl(https, "https://edge.tail1234.ts.net/a"))
        assertEquals(https, NavigationPolicy.recoveryUrl(https, null))
        assertEquals(https, NavigationPolicy.recoveryUrl(https, "https://evil.com/"))
    }

    @Test fun restoredHistoryMustStayOnOrigin() {
        assertEquals(true, NavigationPolicy.historyStaysOnOrigin(https, listOf("$https/a", "$https/b")))
        assertEquals(false, NavigationPolicy.historyStaysOnOrigin(https, listOf("$https/a", "https://evil.com/")))
        assertEquals(true, NavigationPolicy.historyStaysOnOrigin(https, emptyList()))
    }
}
