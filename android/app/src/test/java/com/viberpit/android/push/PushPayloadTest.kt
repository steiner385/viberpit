package com.viberpit.android.push

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class PushPayloadTest {
    private fun parse(json: String): PushPayload = PushPayload.parse(json).also { assertNotNull(json, it) }!!

    @Test fun permissionNeededRoundTrips() {
        val p = parse(
            """{"title":"Bash wants to run","body":"rm -rf build","url":"/sessions/s1","tag":"perm:p1",
               "kind":"permission_needed","sessionId":"s1","permId":"p1","tool":"Bash","dangerous":true}""",
        )
        assertEquals(PushPayload.PERMISSION_NEEDED, p.kind)
        assertEquals("Bash wants to run", p.title)
        assertEquals("rm -rf build", p.body)
        assertEquals("/sessions/s1", p.url)
        assertEquals("perm:p1", p.tag)
        assertEquals("s1", p.sessionId)
        assertEquals("p1", p.permId)
        assertEquals("Bash", p.tool)
        assertTrue(p.dangerous)
        assertTrue(p.canAnswerPermission)
        assertFalse(p.isClear)
    }

    @Test fun needsInputCarriesHandBack() {
        val p = parse("""{"title":"t","body":"b","kind":"needs_input","sessionId":"s1","tag":"session:s1:needs","handBack":true}""")
        assertEquals(PushPayload.NEEDS_INPUT, p.kind)
        assertTrue(p.handBack)
        assertTrue(p.canReply)
        val q = parse("""{"title":"t","body":"b","kind":"needs_input","sessionId":"s1","handBack":false}""")
        assertFalse(q.canReply)
    }

    @Test fun decisionCarriesProposalOrProduct() {
        assertEquals("pr-9", parse("""{"title":"t","kind":"decision_needed","proposalId":"pr-9","tag":"decision:pr-9"}""").proposalId)
        assertEquals("kindash", parse("""{"title":"t","kind":"decision_needed","product":"kindash"}""").product)
    }

    @Test fun otherKindsParse() {
        for (kind in listOf("session_ended", "pr_broke", "ci_systemic_red", "deploy_failed", "brand_new_kind")) {
            assertEquals(kind, parse("""{"title":"t","body":"b","kind":"$kind"}""").kind)
        }
    }

    @Test fun clearNeedsATag() {
        val p = parse("""{"kind":"clear","tag":"perm:p1"}""")
        assertTrue(p.isClear)
        assertEquals("perm:p1", p.tag)
        // A tagless clear would mean "clear everything": never (parity with sw.js).
        assertNull(PushPayload.parse("""{"kind":"clear"}"""))
        assertNull(PushPayload.parse("""{"kind":"clear","tag":""}"""))
    }

    @Test fun legacyPayloadWithoutKindIsGeneric() {
        val p = parse("""{"title":"Session finished","body":"done","url":"/sessions/s1"}""")
        assertEquals("", p.kind)
        assertEquals("Session finished", p.title)
        assertNull(p.tag)
        assertFalse(p.canAnswerPermission)
    }

    @Test fun missingTitleFallsBack() {
        assertEquals("ViberPit", parse("""{"body":"b","kind":"session_ended"}""").title)
    }

    @Test fun wrongTypesAreTolerated() {
        val p = parse("""{"title":"t","kind":"permission_needed","sessionId":"s1","permId":7,"dangerous":"yes","handBack":1}""")
        assertNull(p.permId)
        assertTrue(p.dangerous) // a non-boolean flag on a permission fails closed
        assertFalse(p.canAnswerPermission) // no permId: no Approve/Deny
    }

    @Test fun permissionWithoutDangerousFailsClosed() {
        assertTrue(parse("""{"kind":"permission_needed","sessionId":"s1","permId":"p1","tag":"t"}""").dangerous)
        assertTrue(parse("""{"kind":"permission_needed","dangerous":null}""").dangerous)
        assertTrue(parse("""{"kind":"permission_needed","dangerous":"false"}""").dangerous)
    }

    @Test fun explicitFalseStaysFalseAndOtherKindsAreUnaffected() {
        assertFalse(parse("""{"kind":"permission_needed","dangerous":false}""").dangerous)
        assertFalse(parse("""{"kind":"needs_input","tag":"t"}""").dangerous)
        assertFalse(parse("""{"kind":"decision_needed","tag":"t"}""").dangerous)
    }

    @Test fun pathNavigatingIdsAreDropped() {
        for (bad in listOf(".", "..")) {
            val p = parse("""{"title":"t","kind":"permission_needed","sessionId":"$bad","permId":"$bad","tag":"perm:x"}""")
            assertNull(p.sessionId)
            assertNull(p.permId)
            assertFalse(p.canAnswerPermission)
        }
        assertNull(parse("""{"title":"t","kind":"needs_input","sessionId":"..","handBack":true}""").sessionId)
        assertFalse(PushPayload.isSafeId(""))
        assertTrue(PushPayload.isSafeId("s1"))
        assertTrue(PushPayload.isSafeId("a.b"))
    }

    @Test fun malformedReturnsNull() {
        for (raw in listOf("", "not json", "[1,2]", "null", "{\"title\":", "42")) {
            assertNull(raw, PushPayload.parse(raw))
        }
    }

    @Test fun toStringNeverCarriesContent() {
        val s = parse("""{"title":"secret title","body":"secret body","kind":"needs_input","tag":"x"}""").toString()
        assertFalse(s.contains("secret"))
    }
}
