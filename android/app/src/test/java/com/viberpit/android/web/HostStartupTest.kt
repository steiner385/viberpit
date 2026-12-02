package com.viberpit.android.web

import com.viberpit.android.web.HostStartup.Open
import com.viberpit.android.web.HostStartup.Pick
import org.junit.Assert.assertEquals
import org.junit.Test

class HostStartupTest {
    @Test fun noStoredServerPicksWithoutClearing() =
        assertEquals(Pick(clearActive = false), HostStartup.decide(null, debug = false))

    @Test fun httpsOriginOpens() =
        assertEquals(Open("https://a.ts.net"), HostStartup.decide("https://a.ts.net", debug = false))

    @Test fun rejectedCleartextClearsActiveToBreakTheLaunchLoop() {
        assertEquals(Pick(clearActive = true), HostStartup.decide("http://10.0.2.2:8787", debug = false))
        assertEquals(Pick(clearActive = true), HostStartup.decide("http://example.com", debug = true))
    }

    @Test fun debugCleartextOpens() =
        assertEquals(Open("http://10.0.2.2:8787"), HostStartup.decide("http://10.0.2.2:8787", debug = true))
}
