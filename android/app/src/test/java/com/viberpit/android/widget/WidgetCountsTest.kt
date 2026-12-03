package com.viberpit.android.widget

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class WidgetCountsTest {
    @Test fun `parses the server's summary`() {
        assertEquals(
            WidgetCounts(needsYou = 1, working = 3, waiting = 2, onlyNeedsYouSessionId = "abc-123"),
            WidgetCounts.parse("""{"needsYou":1,"working":3,"waiting":2,"onlyNeedsYouSessionId":"abc-123"}"""),
        )
    }

    @Test fun `zero counts and a null id parse`() {
        assertEquals(
            WidgetCounts(0, 0, 0, null),
            WidgetCounts.parse("""{"needsYou":0,"working":0,"waiting":0,"onlyNeedsYouSessionId":null}"""),
        )
    }

    @Test fun `an absent id is null, and unknown keys are ignored`() {
        assertEquals(WidgetCounts(2, 0, 1, null), WidgetCounts.parse("""{"needsYou":2,"working":0,"waiting":1,"later":true}"""))
    }

    @Test fun `a missing count gives null`() {
        assertNull(WidgetCounts.parse("""{"working":0,"waiting":0}"""))
        assertNull(WidgetCounts.parse("""{"needsYou":0,"waiting":0}"""))
        assertNull(WidgetCounts.parse("""{"needsYou":0,"working":0}"""))
    }

    @Test fun `a negative count gives null`() {
        assertNull(WidgetCounts.parse("""{"needsYou":-1,"working":0,"waiting":0}"""))
        assertNull(WidgetCounts.parse("""{"needsYou":0,"working":-3,"waiting":0}"""))
        assertNull(WidgetCounts.parse("""{"needsYou":0,"working":0,"waiting":-2}"""))
    }

    @Test fun `a count that is not a whole number gives null`() {
        assertNull(WidgetCounts.parse("""{"needsYou":"1","working":0,"waiting":0}"""))
        assertNull(WidgetCounts.parse("""{"needsYou":1.5,"working":0,"waiting":0}"""))
        assertNull(WidgetCounts.parse("""{"needsYou":true,"working":0,"waiting":0}"""))
        assertNull(WidgetCounts.parse("""{"needsYou":null,"working":0,"waiting":0}"""))
        assertNull(WidgetCounts.parse("""{"needsYou":99999999999,"working":0,"waiting":0}"""))
    }

    @Test fun `not JSON, or not an object, gives null`() {
        assertNull(WidgetCounts.parse("nope"))
        assertNull(WidgetCounts.parse("[1,2,3]"))
        assertNull(WidgetCounts.parse(""))
    }

    @Test fun `an unsafe session id is dropped and the counts kept`() {
        for (bad in listOf("\"\"", "\".\"", "\"..\"", "42", "{}")) {
            assertEquals(
                bad,
                WidgetCounts(1, 0, 0, null),
                WidgetCounts.parse("""{"needsYou":1,"working":0,"waiting":0,"onlyNeedsYouSessionId":$bad}"""),
            )
        }
    }

    @Test fun `an id is only kept when exactly one session needs you`() {
        assertEquals(
            WidgetCounts(2, 0, 0, null),
            WidgetCounts.parse("""{"needsYou":2,"working":0,"waiting":0,"onlyNeedsYouSessionId":"abc"}"""),
        )
        assertEquals(
            WidgetCounts(0, 0, 0, null),
            WidgetCounts.parse("""{"needsYou":0,"working":0,"waiting":0,"onlyNeedsYouSessionId":"abc"}"""),
        )
    }
}
