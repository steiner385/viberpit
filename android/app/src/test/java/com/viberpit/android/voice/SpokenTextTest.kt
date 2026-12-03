package com.viberpit.android.voice

import com.viberpit.android.push.ActionOutcome
import com.viberpit.android.push.PushPayload
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Test

class SpokenTextTest {
    private fun item(
        kind: String,
        body: String = "Run the tests",
        title: String = "Bash wants to run",
        dangerous: Boolean = false,
        handBack: Boolean = false,
    ) = PushPayload(kind, title, body, "/s/1", "t", "s1", "p1", "Bash", dangerous, null, null, handBack)

    @Test fun permission() {
        assertEquals("Run the tests. Approve or deny?", SpokenText.announce(item(PushPayload.PERMISSION_NEEDED), locked = false))
        assertEquals("Run the tests. Approve or deny?", SpokenText.announce(item(PushPayload.PERMISSION_NEEDED), locked = true))
    }

    @Test fun dangerousAndLockedDoesNotOfferApprove() {
        val text = SpokenText.announce(item(PushPayload.PERMISSION_NEEDED, dangerous = true), locked = true)
        assertEquals("Run the tests. That one needs you to unlock to approve. Say deny, or skip.", text)
        assertEquals(
            "Run the tests. Approve or deny?",
            SpokenText.announce(item(PushPayload.PERMISSION_NEEDED, dangerous = true), locked = false),
        )
    }

    @Test fun needsInput() {
        assertEquals(
            "Which branch. Say reply and your answer, or skip.",
            SpokenText.announce(item(PushPayload.NEEDS_INPUT, body = "Which branch", handBack = true), locked = false),
        )
        assertEquals(
            "Which branch. Open ViberPit to answer.",
            SpokenText.announce(item(PushPayload.NEEDS_INPUT, body = "Which branch"), locked = false),
        )
    }

    @Test fun decision() {
        assertEquals(
            "Pick a plan. Open ViberPit to decide.",
            SpokenText.announce(item(PushPayload.DECISION_NEEDED, body = "Pick a plan"), locked = false),
        )
    }

    @Test fun stripsUrlsBackticksAndMarkdown() {
        val body = "Run `rm -rf build` see https://example.com/x?y=1 and **bold** [docs](http://a.b/c) # head"
        val text = SpokenText.announce(item(PushPayload.PERMISSION_NEEDED, body = body), locked = false)
        assertEquals("Run rm -rf build see and bold docs head. Approve or deny?", text)
        assertFalse(text.contains("http"))
        assertFalse(text.contains("`"))
    }

    private fun said(body: String) = SpokenText.announce(item(PushPayload.PERMISSION_NEEDED, body = body), locked = false)

    @Test fun lonelyAsterisksAreKept() {
        assertEquals("rm -rf /tmp/*. Approve or deny?", said("rm -rf /tmp/*"))
        assertEquals("ls *.txt *.md. Approve or deny?", said("ls *.txt *.md"))
        assertEquals("rm *.log && rm *.tmp. Approve or deny?", said("rm *.log && rm *.tmp"))
    }

    @Test fun asterisksInsideBacktickSpansAreKept() {
        assertEquals("Run rm -rf /tmp/* now. Approve or deny?", said("Run `rm -rf /tmp/*` now"))
        assertEquals("Run find . -name *.o. Approve or deny?", said("Run ```find . -name *.o```"))
    }

    @Test fun singleStarPairsAreGlobsNotEmphasis() {
        assertEquals("rm -rf *build*. Approve or deny?", said("rm -rf *build*"))
        assertEquals("rm *x y*. Approve or deny?", said("rm *x y*"))
    }

    @Test fun pairedEmphasisIsStripped() {
        assertEquals("a bold word. Approve or deny?", said("a **bold** word"))
        assertEquals("a b c. Approve or deny?", said("a ~~b~~ c"))
    }

    @Test fun emptyBodyFallsBackToTitle() {
        assertEquals(
            "Bash wants to run. Approve or deny?",
            SpokenText.announce(item(PushPayload.PERMISSION_NEEDED, body = ""), locked = false),
        )
        assertEquals(
            "Bash wants to run. Approve or deny?",
            SpokenText.announce(item(PushPayload.PERMISSION_NEEDED, body = "https://example.com/a"), locked = false),
        )
    }

    @Test fun bodyEndingInPunctuationDoesNotDoubleUp() {
        assertEquals(
            "Ready to go? Approve or deny?",
            SpokenText.announce(item(PushPayload.PERMISSION_NEEDED, body = "Ready to go?"), locked = false),
        )
    }

    @Test fun fixedCopy() {
        assertEquals("Sending: use main. Say send or cancel.", SpokenText.readBack("use main"))
        assertEquals("Approved", SpokenText.outcome(ActionOutcome.Approved))
        assertEquals(ActionOutcome.Failed.copy, SpokenText.outcome(ActionOutcome.Failed))
        assertEquals("That one was answered.", SpokenText.cleared)
        assertEquals("Skipped. It's still in the app.", SpokenText.skipped)
    }

    @Test fun started() {
        assertEquals("Voice is on. I'll tell you when something needs you.", SpokenText.started(0))
        assertEquals("Voice is on. 1 session is waiting for you in the app.", SpokenText.started(1))
        assertEquals("Voice is on. 3 sessions are waiting for you in the app.", SpokenText.started(3))
    }

    @Test fun moreWaiting() {
        assertEquals("1 more session is waiting for you in the app.", SpokenText.moreWaiting(1))
        assertEquals("2 more sessions are waiting for you in the app.", SpokenText.moreWaiting(2))
    }
}
