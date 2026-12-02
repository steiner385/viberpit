package com.viberpit.android.web

import com.viberpit.android.web.NavigationPolicy.Decision
import com.viberpit.android.web.NavigationPolicy.PageStart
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

    private fun start(url: String, halted: Boolean, origin: String? = https) =
        NavigationPolicy.onMainFrameStart(origin, url, halted)

    @Test fun mainFrameStartAcceptsSameOriginAndBouncesOffOrigin() {
        assertEquals(PageStart.Accept, start("$https/sessions", halted = false))
        assertEquals(PageStart.Bounce, start("https://evil.com/", halted = false))
        assertEquals(PageStart.Bounce, start("about:blank", halted = false))
    }

    @Test fun haltedStillStopsOffOriginAndSameOriginLoads() {
        // Halt must never fail open: off-origin starts are stopped, without re-entering the governor.
        assertEquals(PageStart.Stop, start("https://evil.com/", halted = true))
        assertEquals(PageStart.Stop, start("$https/sessions", halted = true))
        // The one load the halt path itself issues.
        assertEquals(PageStart.Accept, start(NavigationPolicy.HALTED_URL, halted = true))
    }

    @Test fun offOriginMainFrameRequestsAreBlankedBeforeTheyLoad() {
        // A foreign main-frame document must never get to run script in the host (bridge exposure).
        assertEquals(true, NavigationPolicy.blanksRequest(https, "http://10.0.2.2:18953/submit", mainFrame = true))
        assertEquals(true, NavigationPolicy.blanksRequest(https, "https://edge.tail1234.ts.net:8443/", mainFrame = true))
        assertEquals(true, NavigationPolicy.blanksRequest(null, "$https/", mainFrame = true))
        assertEquals(false, NavigationPolicy.blanksRequest(https, "$https/sessions", mainFrame = true))
        // Subresources (images, fonts, fetches) are the page's business, not the origin lock's.
        assertEquals(false, NavigationPolicy.blanksRequest(https, "https://cdn.example/x.png", mainFrame = false))
    }

    @Test fun mainFrameStartFailsClosedWithoutAnOrigin() {
        assertEquals(PageStart.Stop, start("https://evil.com/", halted = false, origin = null))
        assertEquals(PageStart.Stop, start("$https/", halted = false, origin = null))
    }

    @Test fun deepLinkResolvesAPathOnTheServer() {
        assertEquals("$https/sessions/s1", NavigationPolicy.deepLink(https, https, "/sessions/s1"))
        assertEquals("$https/sessions/s1?x=1#f", NavigationPolicy.deepLink(https, https, "/sessions/s1?x=1#f"))
        assertEquals("$https/sessions/s1", NavigationPolicy.deepLink(https, https, "$https/sessions/s1"))
    }

    @Test fun deepLinkRejectsCrossOrigin() {
        for (path in listOf(
            "https://evil.com/sessions/s1",
            "//evil.com/sessions/s1",
            "https://edge.tail1234.ts.net@evil.com/",
            "http://edge.tail1234.ts.net/sessions/s1",
            "https://edge.tail1234.ts.net:8443/",
            "javascript:alert(1)",
            "intent://x#Intent;end",
            "file:///etc/passwd",
            "/bad path with ^ chars",
        )) {
            assertEquals(path, null, NavigationPolicy.deepLink(https, https, path))
        }
    }

    @Test fun deepLinkRejectsAnotherServersNotification() {
        assertEquals(null, NavigationPolicy.deepLink(https, "https://other.tail1234.ts.net", "/sessions/s1"))
    }

    @Test fun deepLinkWithoutAPathIsNull() {
        assertEquals(null, NavigationPolicy.deepLink(https, https, null))
        assertEquals(null, NavigationPolicy.deepLink(https, https, "  "))
    }
}
