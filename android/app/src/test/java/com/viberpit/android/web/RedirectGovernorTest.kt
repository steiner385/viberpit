package com.viberpit.android.web

import com.viberpit.android.web.RedirectGovernor.Action
import com.viberpit.android.web.RedirectGovernor.Step
import org.junit.Assert.assertEquals
import org.junit.Test

class RedirectGovernorTest {
    @Test fun repeatBouncesEscalateToRootThenHaltWithOneTab() {
        val g = RedirectGovernor()
        assertEquals(Step(Action.RecoverLastGood, openTab = true), g.onBounce(0))
        assertEquals(Step(Action.RecoverLastGood, openTab = false), g.onBounce(500))
        assertEquals(Step(Action.Root, openTab = false), g.onBounce(1_000))
        assertEquals(Step(Action.Halt, openTab = false), g.onBounce(1_500))
        assertEquals(Step(Action.Halt, openTab = false), g.onBounce(60_000)) // sticky
    }

    @Test fun offOriginClickAfterQuietPeriodRoutesNormally() {
        val g = RedirectGovernor()
        g.onBounce(0)
        g.onBounce(100)
        assertEquals(Step(Action.RecoverLastGood, openTab = true), g.onBounce(20_000))
    }

    @Test fun slowBouncesNeverHalt() {
        val g = RedirectGovernor()
        repeat(10) { assertEquals(Action.RecoverLastGood, g.onBounce(it * 11_000L).action) }
    }
}
