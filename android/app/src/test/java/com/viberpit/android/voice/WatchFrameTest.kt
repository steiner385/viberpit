package com.viberpit.android.voice

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class WatchFrameTest {
    @Test fun snapshotParsesAndDropsBadIds() {
        val f = WatchFrame.parse(
            """{"type":"statusSnapshot","sessions":[
              {"sessionId":"a","status":"running","phase":"working"},
              {"sessionId":"..","status":"x","phase":"finished"},
              {"sessionId":"b","status":"idle","phase":"zzz"}]}""",
        ) as WatchFrame.Snapshot
        assertEquals(
            listOf(SessionPhase("a", "running", Phase.Working), SessionPhase("b", "idle", Phase.Other)),
            f.sessions,
        )
    }

    @Test fun statusParses() {
        val f = WatchFrame.parse("""{"type":"status","sessionId":"s1","status":"waiting","phase":"needs_you","updatedAt":"t"}""")
        assertEquals(WatchFrame.Status(SessionPhase("s1", "waiting", Phase.NeedsYou)), f)
    }

    @Test fun statusWithBadIdIsDropped() {
        assertNull(WatchFrame.parse("""{"type":"status","sessionId":".","status":"w","phase":"working"}"""))
        assertNull(WatchFrame.parse("""{"type":"status","status":"w","phase":"working"}"""))
    }

    @Test fun attentionParsesViaPushPayload() {
        val f = WatchFrame.parse("""{"type":"attention","kind":"needs_input","tag":"t1","sessionId":"s1","title":"x"}""")
        assertTrue(f is WatchFrame.Attention)
        assertEquals("t1", (f as WatchFrame.Attention).payload.tag)
        val clear = WatchFrame.parse("""{"type":"attention","kind":"clear","tag":"t1"}""") as WatchFrame.Attention
        assertTrue(clear.payload.isClear)
    }

    @Test fun attentionWithPresentButUnsafeIdIsDropped() {
        assertNull(WatchFrame.parse("""{"type":"attention","kind":"needs_input","tag":"t","sessionId":".."}"""))
        assertNull(WatchFrame.parse("""{"type":"attention","kind":"permission_needed","tag":"t","sessionId":"s","permId":"."}"""))
        assertNull(WatchFrame.parse("""{"type":"attention","kind":"needs_input","tag":"t","sessionId":""}"""))
        assertTrue(WatchFrame.parse("""{"type":"attention","kind":"needs_input","tag":"t"}""") is WatchFrame.Attention)
    }

    @Test fun unknownOrMalformedIsNull() {
        assertNull(WatchFrame.parse("""{"type":"mystery"}"""))
        assertNull(WatchFrame.parse("not json"))
        assertNull(WatchFrame.parse("""{"kind":"clear","tag":"t"}"""))
    }
}
