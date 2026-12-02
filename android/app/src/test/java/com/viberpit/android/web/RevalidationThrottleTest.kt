package com.viberpit.android.web

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class RevalidationThrottleTest {
    @Test fun firstCallRuns() = assertTrue(RevalidationThrottle(60_000).shouldRun(nowMs = 5))

    @Test fun callsInsideTheWindowAreSkipped() {
        val t = RevalidationThrottle(60_000)
        assertTrue(t.shouldRun(1_000))
        assertFalse(t.shouldRun(1_000))
        assertFalse(t.shouldRun(60_999))
        assertTrue(t.shouldRun(61_000))
        assertFalse(t.shouldRun(61_001))
    }

    @Test fun aSkippedCallDoesNotExtendTheWindow() {
        // Resuming every 30 s must still revalidate once a minute, not never.
        val t = RevalidationThrottle(60_000)
        assertTrue(t.shouldRun(0))
        assertFalse(t.shouldRun(30_000))
        assertTrue(t.shouldRun(60_000))
    }

    @Test fun aClockThatGoesBackwardsRuns() {
        // elapsedRealtime never does, but a reset must not lock revalidation out for good.
        val t = RevalidationThrottle(60_000)
        assertTrue(t.shouldRun(100_000))
        assertTrue(t.shouldRun(10))
    }
}
